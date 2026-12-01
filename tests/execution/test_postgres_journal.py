"""Router + service on Ramya's PostgresWriteJournal. Skipped unless a local database URL is set.

Set ACCESSPILOT_TEST_DATABASE_URL to a LOCAL PostgreSQL database (same variable as the
orchestrator's PostgreSQL tests). Each test uses its own schema and drops it afterwards.
"""
import os
import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from shared.schemas import ExecutionRequest, RiskTier, StepStatus, TaskStep
from services.execution.events import InMemoryEventSink
from services.execution.factory import build_mock_service
from services.execution.locks import PostgresAdvisoryKeyLock
from services.execution.router import ExecutionRouter
from services.execution.service import ExecutionService, orchestrator_reconcile_callback
from services.execution.write_journal import IntentStatus
from services.verifier.calendar_verifier import CalendarVerifier
from testbed.app import create_app
from testbed.state import TestbedState
from test_service import _SlowFormAdapter, _SlowStore, _StoreReader

ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}
pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


@pytest.fixture
def pg_journal_factory():
    url = os.environ.get('ACCESSPILOT_TEST_DATABASE_URL')
    if not url:
        pytest.skip('PostgreSQL integration skipped: set ACCESSPILOT_TEST_DATABASE_URL to a local database')
    from services.orchestrator.write_journal import PostgresWriteJournal
    schema = 'orch_' + uuid4().hex[:12]  # the journal only drops test schemas with this prefix
    opened = []

    def make():
        journal = PostgresWriteJournal(url, schema=schema)
        opened.append(journal)
        return journal

    make.url = url
    yield make
    opened[0].drop_schema()


def _req(key='key-00000001'):
    return ExecutionRequest(task_id='t1', idempotency_key=key, step=TaskStep(
        id='create-event', plan_version=1, action='create_calendar_event', application='mock_calendar',
        arguments=dict(ARGS), risk_tier=RiskTier.T1))


def _service(journal, scenario='S1'):
    state = TestbedState(); state.reset(seed=1, scenario=scenario)
    return build_mock_service(client=TestClient(create_app(state)), journal=journal,
                              sink=InMemoryEventSink()), state


@pytest.mark.parametrize('scenario', ['S1', 'S2', 'S4', 'S7'])
def test_scenarios_verify_once_on_the_durable_journal(pg_journal_factory, scenario):
    journal = pg_journal_factory()
    service, state = _service(journal, scenario)
    first = service.execute(_req())
    again = service.execute(_req())
    assert first.decision == again.decision == 'VERIFIED', first.detail
    assert again.routed.dispatch_count == 0 and len(state.events) == 1
    assert journal.get('key-00000001').status == IntentStatus.VERIFIED


def test_restart_reconciles_from_the_durable_journal(pg_journal_factory):
    """A new service (new process) with the same database never resends a verified write."""
    service, state = _service(pg_journal_factory())
    assert service.execute(_req()).decision == 'VERIFIED'
    restarted = build_mock_service(client=service.routers['mock_calendar'].adapters[1].client,
                                   journal=pg_journal_factory())
    out = restarted.execute(_req())
    assert out.decision == 'VERIFIED' and out.routed.dispatch_count == 0 and len(state.events) == 1


def test_two_processes_racing_for_one_key_send_once(pg_journal_factory):
    store = _SlowStore()
    adapter = _SlowFormAdapter(store)
    # Two "processes": separate services, journal objects and locks; they share only the database.
    services = [ExecutionService({'mock_calendar': ExecutionRouter(
        [adapter], journal=pg_journal_factory(), verifier=CalendarVerifier(_StoreReader(store)))},
        key_lock=PostgresAdvisoryKeyLock(pg_journal_factory.url)) for _ in range(2)]
    barrier, results = threading.Barrier(2), []

    def run(service):
        barrier.wait()
        results.append(service.execute(_req()))

    threads = [threading.Thread(target=run, args=(s,)) for s in services]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert adapter.dispatches == 1 and len(store.records) == 1
    assert sorted(r.decision for r in results) == ['VERIFIED', 'VERIFIED']
    assert sorted(r.routed.dispatch_count for r in results) == [0, 1]  # the second only reconciled


def test_advisory_lock_times_out_instead_of_waiting_forever(pg_journal_factory):
    holder = PostgresAdvisoryKeyLock(pg_journal_factory.url)
    waiter = PostgresAdvisoryKeyLock(pg_journal_factory.url, wait_s=0.2)
    pg_journal_factory()  # creates the schema so the fixture can drop it
    with holder('key-00000001'):
        with pytest.raises(Exception, match='lock timeout'):
            with waiter('key-00000001'):
                pass
    with waiter('key-00000001'):  # released: now free
        pass


def test_undo_and_refused_rerun_on_the_durable_journal(pg_journal_factory):
    journal = pg_journal_factory()
    service, state = _service(journal)
    service.execute(_req())
    step = _req().step.model_copy(update={'status': StepStatus.VERIFIED})
    report = orchestrator_reconcile_callback(service, key_for=lambda *_: 'key-00000001')('t1', step, 1)
    assert report.result == 'COMPENSATED' and len(state.events) == 0
    assert journal.get('key-00000001').status == IntentStatus.COMPENSATED
    rerun = service.execute(_req())
    assert rerun.decision == 'IDEMPOTENCY_CONFLICT' and len(state.events) == 0
