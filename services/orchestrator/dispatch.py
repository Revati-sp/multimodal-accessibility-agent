"""Dispatch only steps the task record itself allows.

The planner does not authorize anything. A step is handed to an injected
executor only when its dependencies are verified on the current plan, the task
is not paused or cancelled, and any required approval is bound to the
authenticated user, task, step, plan version, action, arguments, and expiry.
Adapter success is not verification. Pause and cancel do not start new steps;
in-flight writes stay on the step record for reconciliation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from hashlib import sha256
from typing import Any, Callable

from services.orchestrator.planner import MAX_RETRIES
from services.speech_intent.intent import parse_text
from shared.schemas import (
    ExecutionRequest,
    ExecutionResult,
    RiskTier,
    StepStatus,
    TaskStatus,
    TaskStep,
    VerificationResult,
)

ATTEMPT_LIMIT = MAX_RETRIES + 1

_NO_DISPATCH = frozenset({
    TaskStatus.PAUSED,
    TaskStatus.CANCELLED,
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.ESCALATED,
    TaskStatus.RECOVERING,
})
_TERMINAL = frozenset({TaskStatus.COMPLETED, TaskStatus.CANCELLED})
_CONTROL = frozenset({"PAUSE", "RESUME", "STOP", "STATUS", "CORRECT"})
_DECISIONS = frozenset({"APPROVE", "REJECT"})

Executor = Callable[[ExecutionRequest], ExecutionResult]
Verifier = Callable[[ExecutionResult, dict[str, Any]], VerificationResult]


@dataclass(frozen=True)
class BoundApproval:
    user_id: str
    task_id: str
    step_id: str
    plan_version: int
    action: str
    arguments: str
    expires_at: datetime
    approved: bool


@dataclass(frozen=True)
class DispatchReport:
    task_id: str
    plan_version: int
    dispatched: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]


def idempotency_key(task_id: str, step: TaskStep) -> str:
    """Stable identity for one logical write, including a later retry."""
    raw = f"{task_id}|{step.id}|{step.plan_version}|{step.action}|{canonical_arguments(step.arguments)}"
    return sha256(raw.encode()).hexdigest()


def canonical_arguments(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"))


def run_dispatch(
    store,
    task_id: str,
    *,
    executor: Executor,
    user_id: str,
    verifier: Verifier | None = None,
    plan_version: int | None = None,
    now: datetime | None = None,
    allow_reversible_writes: bool = False,
) -> DispatchReport:
    """Hand currently eligible steps to the executor. Does not invent a side effect."""
    if executor is None or not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("invalid transition")
    task = store.records[task_id]
    if plan_version is not None and plan_version != task.plan.version:
        raise ValueError("stale plan version")
    moment = _aware_now(now)
    if task.status in _NO_DISPATCH:
        return DispatchReport(task.task_id, task.plan.version, (), ())

    dispatched: list[str] = []
    skipped: dict[str, str] = {}
    issued: set[str] = set()
    for _ in range(len(task.plan.steps) + 1):
        if task.status in _NO_DISPATCH:
            break
        step = _next_candidate(task, issued)
        if step is None:
            break
        reason = _refusal(
            store,
            task,
            step,
            user_id=user_id,
            now=moment,
            allow_reversible_writes=allow_reversible_writes,
        )
        issued.add(step.id)
        if reason is not None:
            skipped[step.id] = reason
            _apply_refusal(store, task, step, reason)
            continue
        _issue(store, task, step, executor, verifier, user_id, moment, dispatched)
    _refresh_status(task)
    return DispatchReport(
        task.task_id,
        task.plan.version,
        tuple(dispatched),
        tuple(skipped.items()),
    )


def record_decision(
    store,
    task_id: str,
    step_id: str,
    *,
    approved: bool,
    user_id: str,
    plan_version: int,
    expires_at: datetime,
    now: datetime | None = None,
):
    """Bind a decision to one step version. This does not execute the step."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("invalid transition")
    if expires_at is None or expires_at.tzinfo is None:
        raise ValueError("invalid transition")
    moment = _aware_now(now)
    if expires_at <= moment:
        raise ValueError("invalid transition")
    task = store.records[task_id]
    if task.status in _TERMINAL or plan_version != task.plan.version:
        raise ValueError("stale plan version" if plan_version != task.plan.version else "invalid transition")
    step = _find(task, step_id)
    if step is None or step.plan_version != plan_version or step.status not in {StepStatus.PENDING, StepStatus.BLOCKED}:
        raise ValueError("invalid transition")
    store.approvals[(task_id, step_id, plan_version)] = BoundApproval(
        user_id=user_id,
        task_id=task_id,
        step_id=step_id,
        plan_version=plan_version,
        action=step.action,
        arguments=canonical_arguments(step.arguments),
        expires_at=expires_at,
        approved=approved,
    )
    if store.awaiting.get(task_id) == step_id:
        store.awaiting.pop(task_id, None)
    if approved:
        if step.status == StepStatus.BLOCKED:
            step.status = StepStatus.PENDING
        if task.status == TaskStatus.AWAITING_APPROVAL:
            task.status = TaskStatus.READY
    else:
        step.status = StepStatus.BLOCKED
        task.status = TaskStatus.PAUSED
    task.journal.append({
        "kind": "task.updated",
        "action": "APPROVE" if approved else "REJECT",
        "step_id": step_id,
        "plan_version": plan_version,
        "user_id": user_id,
    })
    return task


def apply_control(
    store,
    text: str,
    *,
    user_id: str,
    active_task_id: str | None = None,
    now: datetime | None = None,
    expires_at: datetime | None = None,
    clock=None,
    timezone: str | None = None,
):
    """Route speech. APPROVE and REJECT update the ledger; they are not interrupts."""
    parsed = parse_text(text, active_task_id=active_task_id)
    if parsed.kind in _CONTROL:
        if not parsed.bound or parsed.task_id is None:
            raise ValueError("invalid transition")
        instruction = parsed.instruction if parsed.kind == "CORRECT" else None
        return store.interrupt(
            parsed.task_id,
            parsed.kind,
            instruction,
            clock=clock,
            timezone=timezone,
        )
    if parsed.kind in _DECISIONS:
        if not parsed.bound or parsed.task_id is None:
            raise ValueError("invalid transition")
        step_id = store.awaiting.get(parsed.task_id)
        if step_id is None:
            raise ValueError("invalid transition")
        return record_decision(
            store,
            parsed.task_id,
            step_id,
            approved=parsed.kind == "APPROVE",
            user_id=user_id,
            plan_version=store.records[parsed.task_id].plan.version,
            expires_at=expires_at,
            now=now,
        )
    raise ValueError("invalid transition")


def _issue(store, task, step, executor, verifier, user_id, now, dispatched) -> None:
    key = idempotency_key(task.task_id, step)
    sent_version = task.plan.version
    task.journal.append({
        "kind": "step.ready",
        "step_id": step.id,
        "plan_version": sent_version,
        "idempotency_key": key,
        "action": step.action,
        "arguments": json.loads(canonical_arguments(step.arguments)),
    })
    step.status = StepStatus.RUNNING
    if task.status not in _NO_DISPATCH:
        task.status = TaskStatus.EXECUTING
    if store.awaiting.get(task.task_id) == step.id:
        store.awaiting.pop(task.task_id, None)
    request = ExecutionRequest(
        task_id=task.task_id,
        step=step.model_copy(deep=True),
        idempotency_key=key,
        approved=_approval_matches(
            store.approvals.get((task.task_id, step.id, sent_version)),
            task,
            step,
            user_id,
            now,
        ),
    )
    attempt_key = (task.task_id, step.id, sent_version)
    store.attempts[attempt_key] = store.attempts.get(attempt_key, 0) + 1
    result = executor(request)
    dispatched.append(step.id)
    if task.plan.version != sent_version:
        task.journal.append({
            "kind": "step.uncertain",
            "step_id": step.id,
            "plan_version": sent_version,
            "idempotency_key": key,
            "reason": "stale plan",
        })
        task.status = TaskStatus.ESCALATED
        return
    current = _find(task, step.id)
    if current is None or not _result_matches(result, task.task_id, step.id, sent_version, key):
        if current is not None:
            current.status = StepStatus.UNCERTAIN
        task.status = TaskStatus.ESCALATED
        task.journal.append({
            "kind": "step.uncertain",
            "step_id": step.id,
            "plan_version": sent_version,
            "idempotency_key": key,
            "reason": "unreadable result",
        })
        return
    _apply_result(store, task, current, result, verifier, key, attempt_key)


def _apply_result(store, task, step, result, verifier, key, attempt_key) -> None:
    if verifier is None:
        _apply_unverified(task, step, result, key)
        return
    expected = json.loads(canonical_arguments(step.arguments))
    verification = verifier(result, expected)
    if not isinstance(verification, VerificationResult) or verification.step_id != step.id or verification.task_id != task.task_id:
        step.status = StepStatus.UNCERTAIN
        task.status = TaskStatus.ESCALATED
        _journal_outcome(task, "step.uncertain", step, key, "UNKNOWN")
        return
    if verification.status == "VERIFIED":
        step.status = StepStatus.VERIFIED
        _journal_outcome(task, "step.executed", step, key, result.outcome)
        _journal_outcome(task, "step.verified", step, key, "VERIFIED")
        return
    if verification.status == "UNKNOWN":
        step.status = StepStatus.UNCERTAIN
        task.status = TaskStatus.ESCALATED
        _journal_outcome(task, "step.uncertain", step, key, "UNKNOWN")
        return
    if verification.status == "ABSENT":
        _journal_outcome(task, "step.executed", step, key, "ABSENT")
        if store.attempts.get(attempt_key, 0) >= ATTEMPT_LIMIT:
            step.status = StepStatus.FAILED
            task.status = TaskStatus.FAILED
        else:
            step.status = StepStatus.PENDING
        return
    step.status = StepStatus.UNCERTAIN
    task.status = TaskStatus.ESCALATED
    _journal_outcome(task, "step.uncertain", step, key, "UNKNOWN")


def _apply_unverified(task, step, result, key) -> None:
    """No independent read is available, so success stays unverified."""
    if result.outcome == "SUCCESS":
        _journal_outcome(task, "step.executed", step, key, "SUCCESS")
        if task.status not in _NO_DISPATCH:
            task.status = TaskStatus.EXECUTING
        return
    if result.outcome == "FAILED":
        step.status = StepStatus.FAILED
        task.status = TaskStatus.FAILED
        _journal_outcome(task, "step.executed", step, key, "FAILED")
        return
    step.status = StepStatus.UNCERTAIN
    task.status = TaskStatus.ESCALATED
    _journal_outcome(task, "step.uncertain", step, key, "UNCERTAIN")


def _apply_refusal(store, task, step, reason: str) -> None:
    if reason == "rejected":
        step.status = StepStatus.BLOCKED
        if task.status not in _TERMINAL:
            task.status = TaskStatus.PAUSED
        return
    if reason == "human":
        step.status = StepStatus.BLOCKED
        task.status = TaskStatus.PAUSED
        task.journal.append({
            "kind": "task.interrupted",
            "action": "PAUSE",
            "plan_version": task.plan.version,
            "step_id": step.id,
            "reason": "human_control",
        })
        return
    if reason == "approval":
        _note_approval_request(store, task, step)


def _note_approval_request(store, task, step) -> None:
    store.awaiting[task.task_id] = step.id
    if task.status not in _NO_DISPATCH:
        task.status = TaskStatus.AWAITING_APPROVAL
    marker = (task.task_id, step.id, task.plan.version)
    if marker in store.approval_requests:
        return
    store.approval_requests.add(marker)
    task.journal.append({
        "kind": "approval.requested",
        "step_id": step.id,
        "plan_version": task.plan.version,
        "action": step.action,
    })


def _refusal(store, task, step, *, user_id: str, now: datetime, allow_reversible_writes: bool) -> str | None:
    if step.plan_version != task.plan.version:
        return "stale"
    record = store.approvals.get((task.task_id, step.id, task.plan.version))
    if record is not None and not record.approved:
        return "rejected"
    if step.risk_tier == RiskTier.T3:
        return "human"
    if step.risk_tier == RiskTier.T2 and not _approval_matches(record, task, step, user_id, now):
        return "approval"
    if step.risk_tier == RiskTier.T1 and not allow_reversible_writes:
        return "policy"
    return None


def _approval_matches(record, task, step, user_id: str, now: datetime) -> bool:
    if record is None or not record.approved:
        return False
    return (
        record.user_id == user_id
        and record.task_id == task.task_id
        and record.step_id == step.id
        and record.plan_version == task.plan.version
        and record.plan_version == step.plan_version
        and record.action == step.action
        and record.arguments == canonical_arguments(step.arguments)
        and record.expires_at > now
    )


def _next_candidate(task, issued: set[str]):
    by_id = {step.id: step for step in task.plan.steps}
    for step in task.plan.steps:
        if step.id in issued or step.status != StepStatus.PENDING:
            continue
        deps_ok = _deps_verified(step, by_id, task.plan.version)
        if step.plan_version != task.plan.version:
            if deps_ok:
                return step
            continue
        if deps_ok:
            return step
    return None


def _deps_verified(step, by_id, plan_version: int) -> bool:
    for dep in step.depends_on:
        parent = by_id.get(dep)
        if parent is None or parent.status != StepStatus.VERIFIED or parent.plan_version != plan_version:
            return False
    return True


def _refresh_status(task) -> None:
    if _all_active_verified(task) and task.status != TaskStatus.CANCELLED:
        if task.status != TaskStatus.COMPLETED:
            task.status = TaskStatus.COMPLETED
            task.journal.append({"kind": "task.completed", "plan_version": task.plan.version})
        return
    if task.status in _NO_DISPATCH or task.status == TaskStatus.AWAITING_APPROVAL:
        return
    active = [step for step in task.plan.steps if step.status != StepStatus.INVALIDATED]
    if any(step.status == StepStatus.RUNNING for step in active):
        task.status = TaskStatus.EXECUTING
        return
    task.status = TaskStatus.READY


def _all_active_verified(task) -> bool:
    active = [step for step in task.plan.steps if step.status != StepStatus.INVALIDATED]
    return bool(active) and all(step.status == StepStatus.VERIFIED for step in active)


def _result_matches(result, task_id: str, step_id: str, plan_version: int, key: str) -> bool:
    return (
        isinstance(result, ExecutionResult)
        and result.task_id == task_id
        and result.step_id == step_id
        and result.plan_version == plan_version
        and result.idempotency_key == key
    )


def _journal_outcome(task, kind: str, step, key: str, outcome: str) -> None:
    task.journal.append({
        "kind": kind,
        "step_id": step.id,
        "plan_version": task.plan.version,
        "idempotency_key": key,
        "outcome": outcome,
    })


def _find(task, step_id: str):
    for step in task.plan.steps:
        if step.id == step_id:
            return step
    return None


def _aware_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("invalid transition")
    return now
