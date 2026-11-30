"""PostgreSQL write-intent journal. Skipped unless a local database URL is set.

Set ACCESSPILOT_TEST_DATABASE_URL to a local PostgreSQL database. Cloud
credentials are not used. The test is skipped when that URL is absent.
"""

from threading import Barrier, Thread
import os
from uuid import uuid4

import pytest

from shared.schemas import ExecutionRequest, RiskTier, TaskStep

_SKIP = (
    "PostgreSQL integration skipped: set ACCESSPILOT_TEST_DATABASE_URL to a local database. "
    "Cloud credentials are not used."
)


def _database_url() -> str:
    url = os.environ.get("ACCESSPILOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip(_SKIP)
    return url


def _request(key="key-00000001", date="2026-12-03"):
    step = TaskStep(
        id="create-event",
        plan_version=1,
        action="create_calendar_event",
        application="mock_calendar",
        arguments={"title": "Essay", "date": date},
        risk_tier=RiskTier.T1,
    )
    return ExecutionRequest(task_id="t1", step=step, idempotency_key=key)


@pytest.fixture
def journal():
    from services.orchestrator.write_journal import PostgresWriteJournal

    schema = "orch_" + uuid4().hex[:12]
    opened = PostgresWriteJournal(_database_url(), schema=schema)
    try:
        yield opened
    finally:
        opened.drop_schema()


def test_intended_write_survives_a_new_journal_instance(journal):
    from services.execution.write_journal import IntentStatus

    first = journal.record_intent(_request())
    assert first.status == IntentStatus.INTENDED
    assert [item["status"] for item in first.history] == ["INTENDED"]
    reloaded = type(journal)(_database_url(), schema=journal.schema).get(first.idempotency_key)
    assert reloaded is not None
    assert reloaded.status == IntentStatus.INTENDED
    assert reloaded.arguments == {"title": "Essay", "date": "2026-12-03"}
    assert reloaded.arguments_digest == first.arguments_digest


def test_same_key_records_one_intent_and_a_different_write_conflicts(journal):
    from services.execution.write_journal import IdempotencyConflict, IntentStatus

    journal.record_intent(_request())
    again = journal.record_intent(_request())
    assert again.status == IntentStatus.INTENDED
    assert [item["status"] for item in again.history] == ["INTENDED"]
    with pytest.raises(IdempotencyConflict):
        journal.record_intent(_request(date="2026-12-04"))
    kept = journal.get("key-00000001")
    assert kept.arguments["date"] == "2026-12-03"
    assert kept.status == IntentStatus.INTENDED


def test_only_one_caller_claims_dispatched(journal):
    from services.execution.write_journal import IntentStatus

    journal.record_intent(_request())
    barrier = Barrier(2)
    results = []

    def claim():
        other = type(journal)(_database_url(), schema=journal.schema)
        barrier.wait()
        try:
            other.transition("key-00000001", IntentStatus.DISPATCHED, route="API")
            results.append("won")
        except ValueError as exc:
            results.append(str(exc))

    threads = [Thread(target=claim), Thread(target=claim)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results)[0].startswith("dispatch already claimed")
    assert "won" in results
    saved = type(journal)(_database_url(), schema=journal.schema).get("key-00000001")
    assert saved.status == IntentStatus.DISPATCHED
    assert saved.dispatch_count == 1
    assert [item["status"] for item in saved.history] == ["INTENDED", "DISPATCHED"]


def test_a_proven_absent_write_can_be_dispatched_again(journal):
    from services.execution.write_journal import IntentStatus

    journal.record_intent(_request())
    journal.transition("key-00000001", IntentStatus.DISPATCHED, route="API")
    journal.transition("key-00000001", IntentStatus.ABSENT, route="API")
    again = journal.transition("key-00000001", IntentStatus.DISPATCHED, route="DOM")
    assert again.status == IntentStatus.DISPATCHED
    assert again.dispatch_count == 2
    assert [item["route"] for item in again.history if item["status"] == "DISPATCHED"] == ["API", "DOM"]


def test_verified_stays_terminal_except_for_compensation(journal):
    from services.execution.write_journal import IntentStatus

    journal.record_intent(_request())
    journal.transition("key-00000001", IntentStatus.DISPATCHED, route="API")
    verified = journal.transition("key-00000001", IntentStatus.VERIFIED, external_id="evt-1")
    assert verified.external_id == "evt-1"
    with pytest.raises(ValueError, match="terminal"):
        journal.transition("key-00000001", IntentStatus.DISPATCHED)
    compensated = journal.transition("key-00000001", IntentStatus.COMPENSATED)
    assert compensated.status == IntentStatus.COMPENSATED
    with pytest.raises(ValueError, match="terminal"):
        journal.transition("key-00000001", IntentStatus.DISPATCHED)
    saved = journal.get("key-00000001")
    assert saved.status == IntentStatus.COMPENSATED
    assert saved.external_id == "evt-1"
