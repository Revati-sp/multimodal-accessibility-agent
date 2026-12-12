"""Dispatch runs a step only when the task record allows it."""

from datetime import datetime, timedelta, timezone

import pytest

from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.dispatch import canonical_arguments
from services.orchestrator.summary import summarize
from shared.schemas import ExecutionResult, RiskTier, StepStatus, TaskStatus, VerificationResult

_NOW = datetime(2026, 11, 17, 20, 0, tzinfo=timezone.utc)
_EXP = _NOW + timedelta(hours=1)
_USER = "ramya"


def _store():
    store = MemoryTaskStore()
    view = store.create("Create a calendar reminder for my assignment")
    return store, view


def _result(request, outcome="SUCCESS"):
    return ExecutionResult(
        task_id=request.task_id,
        step_id=request.step.id,
        plan_version=request.step.plan_version,
        route="API",
        outcome=outcome,
        idempotency_key=request.idempotency_key,
        evidence={"source": "test-double"},
    )


def _verifier(status):
    def verify(result, expected):
        return VerificationResult(
            task_id=result.task_id,
            step_id=result.step_id,
            status=status,
            evidence={"expected": expected},
        )

    return verify


def test_verified_chain_journals_the_idempotency_key_before_execution():
    store, view = _store()
    seen = []

    def executor(request):
        ready = store.get(request.task_id).journal[-1]
        assert ready["kind"] == "step.ready"
        assert ready["idempotency_key"] == request.idempotency_key
        assert len(request.idempotency_key) >= 8
        assert request.approved is False
        assert request.step.plan_version == view.plan.version
        seen.append(request.step.id)
        if request.step.id == "create-event":
            assert store.get(request.task_id).plan.steps[0].status == StepStatus.VERIFIED
        return _result(request)

    assert "The task is not done." in summarize(view)["summary"]
    report = store.dispatch(
        view.task_id,
        executor=executor,
        user_id=_USER,
        verifier=_verifier("VERIFIED"),
        allow_reversible_writes=True,
    )
    assert seen == ["read-deadline", "create-event", "verify-event"]
    assert report.dispatched == tuple(seen)
    assert [step.status for step in view.plan.steps] == [StepStatus.VERIFIED] * 3
    assert view.status == TaskStatus.COMPLETED
    assert view.journal[-1]["kind"] == "task.completed"
    assert "The task is done." in summarize(view)["summary"]
    store.dispatch(
        view.task_id,
        executor=executor,
        user_id=_USER,
        verifier=_verifier("VERIFIED"),
        allow_reversible_writes=True,
    )
    assert seen == ["read-deadline", "create-event", "verify-event"]


def test_unverified_step_blocks_its_dependents_and_is_not_sent_twice():
    store, view = _store()
    seen = []

    def executor(request):
        seen.append(request.step.id)
        return _result(request)

    store.dispatch(view.task_id, executor=executor, user_id=_USER)
    store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert seen == ["read-deadline"]
    assert view.plan.steps[0].status == StepStatus.RUNNING
    assert view.plan.steps[1].status == StepStatus.PENDING
    assert view.status == TaskStatus.EXECUTING
    assert "The task is not done." in summarize(view)["summary"]


def test_pause_stops_later_steps_and_keeps_the_inflight_step():
    store, view = _store()
    seen = []

    def executor(request):
        seen.append(request.step.id)
        store.interrupt(view.task_id, "PAUSE")
        return _result(request)

    store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert seen == ["read-deadline"]
    assert view.status == TaskStatus.PAUSED
    assert view.plan.steps[0].status == StepStatus.RUNNING
    paused = next(entry for entry in view.journal if entry.get("reconcile_step_ids"))
    assert paused["action"] == "PAUSE"
    assert paused["reconcile_step_ids"] == ["read-deadline"]
    assert paused["plan_version"] == 1


def test_paused_and_cancelled_tasks_do_not_start_work():
    store, view = _store()

    def executor(request):
        raise AssertionError("executor ran")

    store.interrupt(view.task_id, "PAUSE")
    before = list(view.journal)
    report = store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert report.dispatched == ()
    assert view.journal == before

    store.interrupt(view.task_id, "STOP")
    report = store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert report.dispatched == ()
    assert view.status == TaskStatus.CANCELLED


def test_pause_hands_an_inflight_write_to_reconcile_without_clearing_it():
    store, view = _store()
    view.plan.steps[0].status = StepStatus.RUNNING
    view.plan.steps[1].status = StepStatus.RUNNING
    seen = []
    store.interrupt(
        view.task_id,
        "PAUSE",
        reconcile=lambda task_id, step, version: seen.append((task_id, step.id, step.status, version)),
    )
    assert seen == [(view.task_id, "create-event", StepStatus.RUNNING, 1)]
    assert [step.status for step in view.plan.steps[:2]] == [StepStatus.RUNNING, StepStatus.RUNNING]
    assert view.journal[-1]["reconcile_step_ids"] == ["read-deadline", "create-event"]

    def executor(request):
        raise AssertionError("executor ran")

    store.dispatch(view.task_id, executor=executor, user_id=_USER, allow_reversible_writes=True)


def test_stale_plan_version_does_not_execute():
    store, view = _store()
    before = list(view.journal)

    def executor(request):
        raise AssertionError("executor ran")

    with pytest.raises(ValueError, match="stale plan version"):
        store.dispatch(view.task_id, executor=executor, user_id=_USER, plan_version=view.plan.version + 1)
    assert view.journal == before

    view.plan.steps[0].plan_version = view.plan.version + 3
    report = store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert report.dispatched == ()
    assert ("read-deadline", "stale") in report.skipped


def test_reversible_write_without_policy_waits_for_a_bound_approval():
    """T1 not auto-allowed: the write asks for approval (it no longer stalls silently in READY)."""
    store, view = _store()
    run = lambda: store.dispatch(
        view.task_id,
        executor=lambda request: _result(request),
        user_id=_USER,
        verifier=_verifier("VERIFIED"),
        now=_NOW,
    )
    report = run()
    assert report.dispatched == ("read-deadline",)
    assert ("create-event", "approval") in report.skipped
    assert view.plan.steps[0].status == StepStatus.VERIFIED
    assert view.plan.steps[1].status == StepStatus.PENDING
    assert view.plan.steps[2].status == StepStatus.PENDING
    assert view.status == TaskStatus.AWAITING_APPROVAL
    assert store.awaiting[view.task_id] == "create-event"
    assert [e["kind"] for e in view.journal].count("approval.requested") == 1

    store.decide(view.task_id, "create-event", approved=True, user_id="someone-else",
                 plan_version=view.plan.version, expires_at=_EXP, now=_NOW)
    assert run().dispatched == ()                      # another user's approval does not count
    store.decide(view.task_id, "create-event", approved=True, user_id=_USER,
                 plan_version=view.plan.version, expires_at=_EXP, now=_NOW)
    report = run()
    assert report.dispatched == ("create-event", "verify-event")
    assert view.status == TaskStatus.COMPLETED


def test_approval_is_bound_to_the_user_step_plan_and_arguments():
    store, view = _store()
    view.plan.steps[0].status = StepStatus.VERIFIED
    view.plan.steps[1].risk_tier = RiskTier.T2
    calls = []

    def executor(request):
        calls.append(request)
        return _result(request)

    report = store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_NOW, verifier=_verifier("VERIFIED"))
    assert calls == []
    assert report.skipped == (("create-event", "approval"),)
    assert view.status == TaskStatus.AWAITING_APPROVAL
    assert view.journal[-1] == {
        "kind": "approval.requested",
        "step_id": "create-event",
        "plan_version": 1,
        "action": "create_calendar_event",
    }

    before = list(view.journal)
    with pytest.raises(ValueError, match="stale plan version"):
        store.decide(
            view.task_id,
            "create-event",
            approved=True,
            user_id=_USER,
            plan_version=2,
            expires_at=_EXP,
            now=_NOW,
        )
    assert store.approvals == {}
    assert view.journal == before

    store.apply_text("approve for bob", user_id=_USER, active_task_id=view.task_id, now=_NOW, expires_at=_EXP)
    approval = store.approvals[(view.task_id, "create-event", 1)]
    assert approval.user_id == _USER
    assert approval.approved is True
    assert approval.arguments == canonical_arguments(view.plan.steps[1].arguments)
    assert approval.expires_at == _EXP

    store.dispatch(view.task_id, executor=executor, user_id="bob", now=_NOW, verifier=_verifier("VERIFIED"))
    store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_EXP, verifier=_verifier("VERIFIED"))
    view.plan.steps[1].arguments["note"] = "changed"
    store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_NOW, verifier=_verifier("VERIFIED"))
    assert calls == []
    view.plan.steps[1].arguments.pop("note")

    store.dispatch(
        view.task_id,
        executor=executor,
        user_id=_USER,
        now=_NOW,
        verifier=_verifier("VERIFIED"),
        allow_reversible_writes=True,
    )
    assert [request.step.id for request in calls] == ["create-event", "verify-event"]
    assert calls[0].approved is True
    assert calls[0].step.action == "create_calendar_event"
    assert calls[1].approved is False


def test_spoken_reject_is_applied_and_interrupt_does_not_accept_it():
    store, view = _store()
    view.plan.steps[0].status = StepStatus.VERIFIED
    view.plan.steps[1].risk_tier = RiskTier.T2
    store.dispatch(
        view.task_id,
        executor=lambda request: _result(request),
        user_id=_USER,
        now=_NOW,
    )
    before = list(view.journal)
    with pytest.raises(ValueError, match="invalid transition"):
        store.interrupt(view.task_id, "APPROVE")
    with pytest.raises(ValueError, match="invalid transition"):
        store.interrupt(view.task_id, "REJECT")
    with pytest.raises(ValueError, match="invalid transition"):
        store.apply_text("approve", user_id=_USER, now=_NOW, expires_at=_EXP)
    assert view.journal == before

    store.apply_text(
        "do not approve",
        user_id=_USER,
        active_task_id=view.task_id,
        now=_NOW,
        expires_at=_EXP,
    )
    assert view.plan.steps[1].status == StepStatus.BLOCKED
    assert view.status == TaskStatus.PAUSED
    assert view.journal[-1]["action"] == "REJECT"
    assert view.journal[-1]["user_id"] == _USER

    def executor(request):
        raise AssertionError("executor ran")

    store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_NOW, allow_reversible_writes=True)


def test_human_only_step_is_not_dispatched_when_approved():
    store, view = _store()
    view.plan.steps[0].risk_tier = RiskTier.T3
    store.decide(
        view.task_id,
        "read-deadline",
        approved=True,
        user_id=_USER,
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )

    def executor(request):
        raise AssertionError("executor ran")

    report = store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_NOW)
    assert report.dispatched == ()
    assert ("read-deadline", "human") in report.skipped
    assert view.plan.steps[0].status == StepStatus.BLOCKED
    assert view.status == TaskStatus.PAUSED
    assert view.journal[-1]["reason"] == "human_control"


def test_uncertain_result_is_not_done_and_is_not_retried():
    store, view = _store()
    keys = []

    def executor(request):
        keys.append(request.idempotency_key)
        return _result(request, "UNCERTAIN")

    store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert view.plan.steps[0].status == StepStatus.UNCERTAIN
    assert view.status == TaskStatus.ESCALATED
    assert "The task is not done." in summarize(view)["summary"]
    store.dispatch(view.task_id, executor=executor, user_id=_USER)
    assert keys and len(keys) == 1


def test_read_back_can_verify_an_uncertain_adapter_result():
    store, view = _store()
    store.dispatch(
        view.task_id,
        executor=lambda request: _result(request, "UNCERTAIN"),
        user_id=_USER,
        verifier=_verifier("VERIFIED"),
    )
    assert view.plan.steps[0].status == StepStatus.VERIFIED
    assert any(entry.get("kind") == "step.verified" for entry in view.journal)
    assert view.status != TaskStatus.COMPLETED
    assert view.plan.steps[1].status == StepStatus.PENDING


def test_absent_result_retries_with_the_same_key_then_stops():
    store, view = _store()
    keys = []

    def executor(request):
        keys.append(request.idempotency_key)
        return _result(request)

    for _ in range(3):
        store.dispatch(view.task_id, executor=executor, user_id=_USER, verifier=_verifier("ABSENT"))
    assert len(keys) == 3
    assert len(set(keys)) == 1
    assert view.plan.steps[0].status == StepStatus.FAILED
    assert view.status == TaskStatus.FAILED
    store.dispatch(view.task_id, executor=executor, user_id=_USER, verifier=_verifier("ABSENT"))
    assert len(keys) == 3


def test_unknown_verification_is_not_retried():
    store, view = _store()
    calls = []

    def executor(request):
        calls.append(request.idempotency_key)
        return _result(request)

    store.dispatch(view.task_id, executor=executor, user_id=_USER, verifier=_verifier("UNKNOWN"))
    assert view.plan.steps[0].status == StepStatus.UNCERTAIN
    assert view.status == TaskStatus.ESCALATED
    store.dispatch(view.task_id, executor=executor, user_id=_USER, verifier=_verifier("UNKNOWN"))
    assert len(calls) == 1


def test_running_write_is_reconciled_on_correction_and_not_sent_again():
    store, view = _store()
    view.plan.steps[1].status = StepStatus.RUNNING
    seen = []
    corrected = store.interrupt(
        view.task_id,
        "CORRECT",
        "Actually Thursday",
        reconcile=lambda task_id, step, version: seen.append((task_id, step.id, step.status, version)),
    )
    assert seen == [(view.task_id, "create-event", StepStatus.RUNNING, 1)]
    assert corrected.plan.version == 2
    assert corrected.plan.steps[1].status == StepStatus.RUNNING
    assert corrected.status == TaskStatus.PAUSED

    calls = []
    store.interrupt(view.task_id, "RESUME")
    store.dispatch(
        view.task_id,
        executor=lambda request: calls.append(request.step.id) or _result(request),
        user_id=_USER,
        verifier=_verifier("VERIFIED"),
        allow_reversible_writes=True,
    )
    assert calls == ["read-deadline"]
    assert view.plan.steps[1].status == StepStatus.RUNNING


def test_approval_from_an_older_plan_cannot_authorize_the_new_one():
    store, view = _store()
    view.plan.steps[0].status = StepStatus.VERIFIED
    view.plan.steps[1].risk_tier = RiskTier.T2
    store.dispatch(view.task_id, executor=lambda request: _result(request), user_id=_USER, now=_NOW)
    store.decide(
        view.task_id,
        "create-event",
        approved=True,
        user_id=_USER,
        plan_version=1,
        expires_at=_EXP,
        now=_NOW,
    )
    store.interrupt(view.task_id, "CORRECT", "Actually Thursday")
    assert view.plan.version == 2
    assert view.plan.steps[0].status == StepStatus.VERIFIED

    def executor(request):
        raise AssertionError("executor ran")

    store.interrupt(view.task_id, "RESUME")
    report = store.dispatch(
        view.task_id,
        executor=executor,
        user_id=_USER,
        now=_NOW,
        plan_version=2,
        allow_reversible_writes=True,
    )
    assert report.dispatched == ()
    assert view.status == TaskStatus.AWAITING_APPROVAL
    with pytest.raises(ValueError, match="stale plan version"):
        store.dispatch(view.task_id, executor=executor, user_id=_USER, now=_NOW, plan_version=1)
