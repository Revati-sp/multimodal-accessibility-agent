"""Execution service working with the rest of the system (offline, mock testbed only).

Covers: a durable journal refusing a send, internal errors, the wiring function
(``factory.py``), the orchestrator hand-back (``reconcile`` callback), Ramya's orchestrator
end to end, and Yukta's Redis event sink on fakeredis. Ground truth is read from
TestbedState directly.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from shared.schemas import ExecutionRequest, RiskTier, StepStatus, TaskEvent, TaskStatus, TaskStep
from services.execution.events import InMemoryEventSink
from services.execution.factory import build_mock_service, build_service_from_env
from services.execution.service import ExecutionService, orchestrator_reconcile_callback
from services.execution.write_journal import InMemoryWriteJournal, IntentStatus
from testbed.app import create_app
from testbed.state import TestbedState

ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}
ZONE = 'America/Los_Angeles'
CLOCK = datetime(2026, 11, 17, 15, 0, tzinfo=ZoneInfo(ZONE))
pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


def _service(scenario='S1', *, journal=None, sink=None, **kw):
    state = TestbedState(); state.reset(seed=1, scenario=scenario)
    client = TestClient(create_app(state))
    service = build_mock_service(client=client, journal=journal or InMemoryWriteJournal(),
                                 sink=sink if sink is not None else InMemoryEventSink(), **kw)
    return service, state


def _req(key='key-00000001', args=ARGS, tier=RiskTier.T1, action='create_calendar_event', step_id='create-event'):
    return ExecutionRequest(task_id='t1', idempotency_key=key, step=TaskStep(
        id=step_id, plan_version=1, action=action, application='mock_calendar', arguments=dict(args), risk_tier=tier))


# ---- a durable journal refusing the send (another process holds the key) ----------------------

class _ClaimedJournal(InMemoryWriteJournal):
    """Behaves like PostgresWriteJournal when another caller already claimed the send."""

    def transition(self, key, status, **kw):
        if status == IntentStatus.DISPATCHED:
            raise ValueError(f'dispatch already claimed for {key!r}')
        return super().transition(key, status, **kw)


def test_claimed_elsewhere_and_not_yet_visible_escalates_without_sending():
    service, state = _service(journal=_ClaimedJournal())
    out = service.execute(_req())
    assert out.decision == 'ESCALATED' and out.retry_safe is False
    assert out.routed.dispatch_count == 0 and len(state.events) == 0
    assert out.events[-1].kind == 'step.uncertain'


def test_claimed_elsewhere_and_already_written_is_verified_without_sending():
    service, state = _service(journal=_ClaimedJournal())
    state.create_event(title=ARGS['title'], date=ARGS['date'], start_time=ARGS['start_time'],
                       idempotency_key='key-00000001', via='API')
    out = service.execute(_req())
    assert out.decision == 'VERIFIED' and out.routed.dispatch_count == 0 and len(state.events) == 1


class _BrokenJournal(InMemoryWriteJournal):
    def record_intent(self, request):
        raise ConnectionError('database down')


def test_internal_error_is_escalated_with_a_final_event_never_raised():
    service, state = _service(journal=_BrokenJournal())
    out = service.execute(_req())
    assert (out.decision, out.step_status, out.retry_safe) == ('ESCALATED', StepStatus.UNCERTAIN, False)
    assert 'ConnectionError' in out.detail and out.events[-1].kind == 'step.uncertain'
    assert len(state.events) == 0


# ---- wiring function ------------------------------------------------------------------------------

def test_factory_service_runs_read_create_verify():
    service, state = _service('S2')
    target = state.assignments[0]
    read = service.execute(ExecutionRequest(task_id='t1', idempotency_key='read-0000001', step=TaskStep(
        id='read-deadline', plan_version=1, action='read_deadline', application='student_portal',
        arguments={'assignment_id': target.id}, risk_tier=RiskTier.T0)))
    assert read.decision == 'READ_OK'
    create = service.execute(_req())
    assert create.decision == 'VERIFIED' and create.routed.attempts[-1].route == 'DOM'  # S2: API down
    verify = service.execute(_req(key='verify-00001', args={'idempotency_key': 'key-00000001'},
                                  tier=RiskTier.T0, action='verify_calendar_event', step_id='verify-event'))
    assert verify.decision == 'VERIFIED' and len(state.events) == 1


def test_factory_routes_are_api_dom_gui_and_gui_can_be_left_out():
    service, _ = _service()
    assert [a.route for a in service.routers['mock_calendar'].adapters] == ['API', 'API', 'DOM', 'GUI']
    service, _ = _service(include_mock_gui=False)
    assert 'GUI' not in [a.route for a in service.routers['mock_calendar'].adapters]


def test_from_env_requires_testbed_url_and_durable_journal():
    with pytest.raises(ValueError, match='ACCESSPILOT_TESTBED_URL'):
        build_service_from_env(env={})
    with pytest.raises(ValueError, match='DATABASE_URL'):
        build_service_from_env(env={'ACCESSPILOT_TESTBED_URL': 'http://127.0.0.1:9'})
    with pytest.raises(ValueError, match='ALLOW_T1_WRITES'):
        build_service_from_env(env={'ACCESSPILOT_TESTBED_URL': 'http://127.0.0.1:9',
                                    'ACCESSPILOT_ALLOW_IN_MEMORY': '1', 'ACCESSPILOT_ALLOW_T1_WRITES': 'yes'})


def test_from_env_in_memory_dev_mode_and_t1_policy():
    env = {'ACCESSPILOT_TESTBED_URL': 'http://127.0.0.1:9', 'ACCESSPILOT_ALLOW_IN_MEMORY': '1',
           'ACCESSPILOT_ALLOW_T1_WRITES': '0'}
    service = build_service_from_env(env=env)
    assert set(service.routers) == {'student_portal', 'mock_calendar'}
    out = service.execute(_req())  # T1 not auto-allowed: blocked before any network call
    assert out.decision == 'NOT_AUTHORIZED' and out.events[-1].kind == 'approval.requested'


# ---- orchestrator hand-back (pause / stop / correction) -------------------------------------------

def _step(status, args=ARGS, tier=RiskTier.T1):
    return TaskStep(id='create-event', plan_version=1, action='create_calendar_event',
                    application='mock_calendar', arguments=dict(args), risk_tier=tier, status=status)


def _callback(service):
    return orchestrator_reconcile_callback(service, key_for=lambda task_id, step: 'key-00000001')


def test_running_write_on_pause_is_only_checked_never_undone():
    service, state = _service()
    service.execute(_req())
    report = _callback(service)('t1', _step(StepStatus.RUNNING), 1)
    assert report.result == 'VERIFIED' and len(state.events) == 1
    handback = service.sink.events[-1]
    assert handback.kind == 'task.updated' and handback.payload['handback'] is True
    assert handback.payload['final'] is False and handback.payload['result'] == 'VERIFIED'


def test_running_write_never_sent_reports_nothing_sent():
    service, _ = _service()
    assert _callback(service)('t1', _step(StepStatus.RUNNING), 1).result == 'NOTHING_SENT'


def test_obsolete_verified_create_is_undone_once_and_confirmed():
    service, state = _service()
    service.execute(_req())
    callback = _callback(service)
    report = callback('t1', _step(StepStatus.VERIFIED), 1)
    assert report.result == 'COMPENSATED' and report.compensation.before['title'] == ARGS['title']
    assert len(state.events) == 0
    assert service.routers['mock_calendar'].journal.get('key-00000001').status == IntentStatus.COMPENSATED
    assert callback('t1', _step(StepStatus.VERIFIED), 1).result == 'ALREADY_COMPENSATED'


def test_obsolete_verified_update_restores_before_state():
    service, state = _service()
    eid = service.execute(_req()).verification.evidence['external_id']
    upd_args = {'event_id': eid, 'date': '2026-12-05'}
    service.execute(_req(key='key-upd-00001', args=upd_args, action='update_calendar_event', step_id='update-event'))
    assert state.events[eid]['date'] == '2026-12-05'
    step = TaskStep(id='update-event', plan_version=1, action='update_calendar_event', application='mock_calendar',
                    arguments=upd_args, risk_tier=RiskTier.T1, status=StepStatus.VERIFIED)
    report = orchestrator_reconcile_callback(service, key_for=lambda *_: 'key-upd-00001')('t1', step, 1)
    assert report.result == 'COMPENSATED' and state.events[eid]['date'] == '2026-12-03'


def test_unconfirmed_write_is_never_undone():
    service, state = _service('S4', include_mock_gui=False)
    service.routers['mock_calendar'].verifier.reader.readers.pop()  # only the REST reader (down in S4)
    assert service.execute(_req()).decision == 'ESCALATED'
    report = _callback(service)('t1', _step(StepStatus.VERIFIED), 1)
    assert report.result == 'NOT_UNDONE' and len(state.events) == 1


def test_t2_write_is_not_undone_without_approval():
    service, state = _service()
    service.execute(_req())  # sent as T1 here; the orchestrator now says the step is T2
    report = _callback(service)('t1', _step(StepStatus.VERIFIED, tier=RiskTier.T2), 1)
    assert report.result == 'NOT_UNDONE' and 'approval' in report.detail and len(state.events) == 1


# ---- Ramya's orchestrator, end to end on the mock testbed --------------------------------------------

def test_orchestrator_pause_then_date_correction_undoes_the_obsolete_event():
    from services.orchestrator.core import MemoryTaskStore
    service, state = _service()
    store = MemoryTaskStore()
    task = store.create('Create a calendar reminder for my assignment', clock=CLOCK, timezone=ZONE)
    task.plan.steps[0].arguments['assignment_id'] = state.assignments[0].id
    callback = orchestrator_reconcile_callback(service)  # Ramya's real idempotency_key
    real = service.execute

    def execute_then_pause(request):
        out = real(request)
        if request.step.id == 'create-event':
            store.interrupt(task.task_id, 'PAUSE', reconcile=callback)
        return out

    service.execute = execute_then_pause
    store.dispatch(task.task_id, service=service, user_id='tester', allow_reversible_writes=True)
    assert task.status == TaskStatus.PAUSED and len(state.events) == 1
    old = next(iter(state.events.values()))

    store.interrupt(task.task_id, 'CORRECT', 'Remind me Friday at 5 pm', clock=CLOCK, timezone=ZONE,
                    reconcile=callback)
    assert len(state.events) == 0, 'the obsolete event was undone'
    results = [e.payload['result'] for e in service.sink.events if e.payload.get('handback')]
    assert results == ['VERIFIED', 'COMPENSATED']
    assert old['date'] != task.plan.steps[1].arguments['date']


# ---- Yukta's Redis Streams sink ---------------------------------------------------------------------

def test_events_reach_redis_streams_in_order():
    fakeredis = pytest.importorskip('fakeredis', reason='fakeredis not installed (requirements-platform.txt)')
    from services.gateway.events import RedisStreamSink, task_stream
    client = fakeredis.FakeRedis(decode_responses=True)
    service, _ = _service('S2', sink=RedisStreamSink(client))
    out = service.execute(_req())
    assert out.decision == 'VERIFIED' and out.publish_failures == 0
    frames = client.xrange(task_stream('t1'))
    stored = [TaskEvent.model_validate_json(fields['event']) for _, fields in frames]
    assert [e.event_id for e in stored] == [e.event_id for e in out.events]
    assert stored[-1].payload['final'] is True and stored[-1].kind == 'step.verified'
