"""PostgreSQL approval ledger. Skipped unless a local database URL is set.

Set ACCESSPILOT_TEST_DATABASE_URL to a local PostgreSQL database. Cloud
credentials are not used. The test is skipped when that URL is absent.
"""

from datetime import datetime, timedelta, timezone
from threading import Barrier, Thread
import os
from uuid import uuid4

import pytest

from services.execution.approvals import ApprovalGrant, arguments_digest, authorize
from shared.schemas import ExecutionRequest, RiskTier, TaskStep

_NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
_ARGS = {"title": "CS 601 essay", "date": "2026-12-03"}
_SKIP = (
    "PostgreSQL integration skipped: set ACCESSPILOT_TEST_DATABASE_URL to a local database. "
    "Cloud credentials are not used."
)


def _database_url() -> str:
    url = os.environ.get("ACCESSPILOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip(_SKIP)
    return url


def _request(key="key-00000001", args=_ARGS, version=1, tier=RiskTier.T2):
    step = TaskStep(
        id="create-event",
        plan_version=version,
        action="create_calendar_event",
        application="mock_calendar",
        arguments=dict(args),
        risk_tier=tier,
    )
    return ExecutionRequest(task_id="t1", step=step, idempotency_key=key)


def _grant(approval_id="a1", args=_ARGS, version=1, expires=_NOW + timedelta(minutes=5)):
    return ApprovalGrant(
        approval_id=approval_id,
        user_id="ramya",
        task_id="t1",
        step_id="create-event",
        plan_version=version,
        action="create_calendar_event",
        arguments_digest=arguments_digest(args),
        expires_at=expires,
    )


@pytest.fixture
def ledger():
    from services.orchestrator.approvals import PostgresApprovalLedger

    schema = "orch_" + uuid4().hex[:12]
    opened = PostgresApprovalLedger(_database_url(), schema=schema)
    try:
        yield opened
    finally:
        opened.drop_schema()


def test_grant_survives_a_new_ledger_and_matches_only_its_step_version(ledger):
    ledger.add(_grant())
    ledger.add(_grant(approval_id="other-step", version=2))
    reloaded = type(ledger)(_database_url(), schema=ledger.schema)
    found = reloaded.grants_for(task_id="t1", step_id="create-event", plan_version=1)
    assert [grant.approval_id for grant in found] == ["a1"]
    assert found[0].user_id == "ramya"
    assert found[0].arguments_digest == arguments_digest(_ARGS)
    assert found[0].expires_at == _NOW + timedelta(minutes=5)


def test_authorize_accepts_one_bound_grant_and_rejects_a_replay(ledger):
    ledger.add(_grant())
    assert authorize(_request(), ledger, now=_NOW).allowed
    assert authorize(_request(), ledger, now=_NOW).allowed
    replay = authorize(_request(key="key-99999999"), ledger, now=_NOW)
    assert not replay.allowed and "replay" in replay.reason
    assert not authorize(_request(args={**_ARGS, "date": "2026-12-04"}), ledger, now=_NOW).allowed
    assert not authorize(_request(version=2), ledger, now=_NOW).allowed
    saved = type(ledger)(_database_url(), schema=ledger.schema)
    assert saved.consume("a1", "key-00000001") is True
    assert saved.consume("a1", "key-99999999") is False


def test_expired_or_missing_grant_is_not_a_claim(ledger):
    ledger.add(_grant(expires=_NOW - timedelta(seconds=1)))
    assert not authorize(_request(), ledger, now=_NOW).allowed
    assert ledger.consume("missing", "key-00000001") is False


def test_two_callers_cannot_claim_one_grant_for_different_writes(ledger):
    ledger.add(_grant())
    barrier = Barrier(2)
    results = []

    def claim(key):
        other = type(ledger)(_database_url(), schema=ledger.schema)
        barrier.wait()
        results.append(other.consume("a1", key))

    threads = [Thread(target=claim, args=("key-00000001",)), Thread(target=claim, args=("key-99999999",))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, True]
    saved = type(ledger)(_database_url(), schema=ledger.schema)
    assert saved.consume("a1", "key-00000001") or saved.consume("a1", "key-99999999")
    assert saved.consume("a1", "key-00000001") != saved.consume("a1", "key-99999999")
