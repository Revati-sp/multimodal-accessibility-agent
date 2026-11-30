"""PostgreSQL task store. Skipped unless a local database URL is set.

Set ACCESSPILOT_TEST_DATABASE_URL to a local PostgreSQL database. Cloud
credentials are not used. The test is skipped when that URL is absent.
"""

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest

from services.execution.approvals import authorize
from services.orchestrator.approvals import PostgresApprovalLedger
from services.orchestrator.durable import PostgresTaskStore
from shared.schemas import ExecutionRequest, ExecutionResult, RiskTier, StepStatus, TaskStatus

_NOW = datetime(2026, 11, 17, 20, 0, tzinfo=timezone.utc)
_EXP = _NOW + timedelta(hours=1)
_SKIP = (
    "PostgreSQL integration skipped: set ACCESSPILOT_TEST_DATABASE_URL to a local database. "
    "Cloud credentials are not used."
)


def _database_url() -> str:
    url = os.environ.get("ACCESSPILOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip(_SKIP)
    return url


@pytest.fixture
def store():
    schema = "orch_" + uuid4().hex[:12]
    opened = PostgresTaskStore(_database_url(), schema=schema)
    try:
        yield opened
    finally:
        opened.drop_schema()


def _success(request):
    return ExecutionResult(
        task_id=request.task_id,
        step_id=request.step.id,
        plan_version=request.step.plan_version,
        route="API",
        outcome="SUCCESS",
        idempotency_key=request.idempotency_key,
        evidence={"source": "test-double"},
    )


def test_task_owner_survives_reload_and_a_blank_user_is_rejected(store):
    view = store.create("Create a calendar reminder for my assignment", user_id=" ramya ")
    assert store.owner(view.task_id) == "ramya"
    reloaded = store.reopen()
    reloaded.interrupt(view.task_id, "PAUSE")
    assert reloaded.owner(view.task_id) == "ramya"
    with pytest.raises(ValueError):
        store.create("Create a calendar reminder for my assignment", user_id="  ")


def test_reloaded_paused_task_does_not_dispatch_a_running_step(store):
    view = store.create("Create a calendar reminder for my assignment", user_id="ramya")

    def executor(request):
        called.append(request.step.id)
        store.interrupt(view.task_id, "PAUSE")
        return _success(request)

    called = []
    store.dispatch(view.task_id, executor=executor, user_id="ramya")
    assert called == ["read-deadline"]

    reloaded = store.reopen()

    def again(request):
        raise AssertionError("executor ran after reload")

    report = reloaded.dispatch(view.task_id, executor=again, user_id="ramya")
    loaded = reloaded.get(view.task_id)
    assert report.dispatched == ()
    assert loaded.status == TaskStatus.PAUSED
    assert loaded.plan.version == 1
    assert loaded.plan.steps[0].id == "read-deadline"
    assert loaded.plan.steps[0].status == StepStatus.RUNNING
    assert loaded.plan.steps[1].status == StepStatus.PENDING
    paused = next(entry for entry in loaded.journal if entry.get("reconcile_step_ids"))
    assert paused["action"] == "PAUSE"
    assert paused["reconcile_step_ids"] == ["read-deadline"]
    assert paused["plan_version"] == 1


def test_failed_dispatch_does_not_commit_status_or_journal(store):
    view = store.create("Create a calendar reminder for my assignment", user_id="ramya")

    def executor(request):
        raise RuntimeError("executor failed")

    with pytest.raises(RuntimeError, match="executor failed"):
        store.dispatch(view.task_id, executor=executor, user_id="ramya")

    loaded = store.reopen().get(view.task_id)
    assert loaded.status == TaskStatus.CREATED
    assert [step.status for step in loaded.plan.steps] == [StepStatus.PENDING] * 3
    assert loaded.journal == [
        {"kind": "task.created", "message": "Mock plan created; no external action executed"}
    ]


def test_plan_versions_survive_reload(store):
    view = store.create("Create a calendar reminder for my assignment", user_id="ramya")
    store.interrupt(view.task_id, "CORRECT", "Actually Thursday")
    reloaded = store.reopen()
    loaded = reloaded.get(view.task_id)
    assert loaded.status == TaskStatus.PAUSED
    assert loaded.instruction == view.instruction
    assert loaded.plan.version == 2
    assert loaded.plan.goal == "Actually Thursday"
    assert reloaded.plan_versions(view.task_id) == [1, 2]


def test_approval_records_a_grant_and_rejection_removes_it(store):
    view = store.create("Create a calendar reminder for my assignment", user_id="ramya")
    write = view.plan.steps[1]
    store.decide(
        view.task_id,
        write.id,
        approved=True,
        user_id="ramya",
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )
    ledger = PostgresApprovalLedger(_database_url(), schema=store.schema)
    request = ExecutionRequest(
        task_id=view.task_id,
        step=write.model_copy(update={"risk_tier": RiskTier.T2}),
        idempotency_key="key-00000001",
    )
    assert authorize(request, ledger, now=_NOW).allowed
    assert authorize(request, ledger, now=_NOW).allowed
    assert not authorize(
        request.model_copy(update={"idempotency_key": "key-99999999"}),
        ledger,
        now=_NOW,
    ).allowed

    read = view.plan.steps[0]
    store.decide(
        view.task_id,
        read.id,
        approved=True,
        user_id="ramya",
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )
    store.decide(
        view.task_id,
        read.id,
        approved=False,
        user_id="ramya",
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )
    assert ledger.grants_for(task_id=view.task_id, step_id=read.id, plan_version=1) == []
    assert len(ledger.grants_for(task_id=view.task_id, step_id=write.id, plan_version=1)) == 1


def test_rejection_survives_reload(store):
    view = store.create("Create a calendar reminder for my assignment", user_id="ramya")
    store.decide(
        view.task_id,
        "read-deadline",
        approved=False,
        user_id="ramya",
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )
    reloaded = store.reopen()
    loaded = reloaded.get(view.task_id)
    assert loaded.status == TaskStatus.PAUSED
    assert loaded.plan.steps[0].status == StepStatus.BLOCKED
    assert loaded.journal[-1]["action"] == "REJECT"
    assert loaded.journal[-1]["user_id"] == "ramya"

    def executor(request):
        raise AssertionError("rejected step ran")

    reloaded.dispatch(view.task_id, executor=executor, user_id="ramya", now=_NOW)
