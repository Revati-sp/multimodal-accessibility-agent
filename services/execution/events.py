"""Task events emitted by the execution service (frozen ``TaskEvent`` v1.0.0, docs/event-contracts.md).

Two event shapes are emitted per step execution, in this order:

1. **Attempt events** (``payload.final == False``), kind ``step.executed``: one per dispatch to a
   route, sent after that dispatch has been reconciled by read-back. Progress only; never decide
   step status from them.
2. **One final event** (``payload.final == True``): the outcome the orchestrator acts on.

Final event kind by decision (only the frozen kinds are used):

| decision                                   | kind                 | step_status |
|--------------------------------------------|----------------------|-------------|
| VERIFIED, READ_OK                          | step.verified        | VERIFIED    |
| ESCALATED, UNVERIFIED_BASELINE             | step.uncertain       | UNCERTAIN   |
| ROUTES_EXHAUSTED, READ_FAILED, ABSENT      | step.executed        | FAILED      |
| NOT_AUTHORIZED (T1/T2)                     | approval.requested   | BLOCKED     |
| NOT_AUTHORIZED (T3)                        | task.interrupted     | BLOCKED     |
| IDEMPOTENCY_CONFLICT, INVALID_REQUEST      | task.updated         | BLOCKED     |

Payloads carry ids, codes and counts only: no page text, record contents, arguments, error
messages from external systems, credentials or tokens. Data a step read (e.g. a deadline) is
returned to the caller in ``StepOutcome.execution``, not put on the event stream.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Protocol

from shared.schemas import ExecutionRequest, RiskTier, StepStatus, TaskEvent

from .router import RouteAttempt


class NextAction(str, Enum):
    """What the orchestrator should do next. Advisory: the orchestrator owns task state."""

    CONTINUE = 'CONTINUE'                    # step done; dependants may run
    RETRY_OR_REPLAN = 'RETRY_OR_REPLAN'      # proven nothing written: same key may be re-run
    REPLAN = 'REPLAN'                        # this logical write is closed (undone); plan a new one
    REQUEST_APPROVAL = 'REQUEST_APPROVAL'    # ask the user for a bound approval, then re-run
    HUMAN_TAKEOVER = 'HUMAN_TAKEOVER'        # T3: the user must act directly
    ESCALATE_TO_HUMAN = 'ESCALATE_TO_HUMAN'  # outcome unknown: do NOT resend; explain and ask
    FIX_REQUEST = 'FIX_REQUEST'              # malformed step/request; a re-run cannot succeed


FINAL_KIND = {
    'VERIFIED': 'step.verified',
    'READ_OK': 'step.verified',
    'ESCALATED': 'step.uncertain',
    'UNVERIFIED_BASELINE': 'step.uncertain',
    'ROUTES_EXHAUSTED': 'step.executed',
    'READ_FAILED': 'step.executed',
    'ABSENT': 'step.executed',
    'IDEMPOTENCY_CONFLICT': 'task.updated',
    'INVALID_REQUEST': 'task.updated',
    # NOT_AUTHORIZED depends on the tier: see final_kind()
}


class EventSink(Protocol):
    """Where events go. The gateway's Redis Streams publisher implements this."""

    def publish(self, event: TaskEvent) -> None: ...


class InMemoryEventSink:
    """TEST/DEV ONLY: keeps events in a list, in publish order."""

    def __init__(self) -> None:
        self.events: list[TaskEvent] = []

    def publish(self, event: TaskEvent) -> None:
        self.events.append(event)

    def for_task(self, task_id: str) -> list[TaskEvent]:
        return [e for e in self.events if e.task_id == task_id]


def final_kind(decision: str, tier: RiskTier) -> str:
    if decision == 'NOT_AUTHORIZED':
        return 'task.interrupted' if tier == RiskTier.T3 else 'approval.requested'
    return FINAL_KIND[decision]


def attempt_event(request: ExecutionRequest, attempt: RouteAttempt, number: int) -> TaskEvent:
    return TaskEvent(
        task_id=request.task_id, plan_version=request.step.plan_version, kind='step.executed',
        payload={
            'final': False,
            'step_id': request.step.id,
            'idempotency_key': request.idempotency_key,
            'attempt': number,
            'route': attempt.route,
            'adapter': attempt.adapter,
            'outcome': attempt.outcome,              # adapter's belief only
            'verification': attempt.verification,    # VERIFIED / ABSENT / UNKNOWN / None (reads)
            'reconcile': attempt.decision,           # recovery decision for this attempt
            'error_category': attempt.error_category,
        })


def reconcile_event(task_id: str, plan_version: int, payload: dict[str, Any]) -> TaskEvent:
    """Progress note after the orchestrator handed a write back (pause/stop/correction)."""
    return TaskEvent(task_id=task_id, plan_version=plan_version, kind='task.updated',
                     payload={'final': False, 'handback': True, **payload})


def final_event(request: ExecutionRequest, *, decision: str, tier: RiskTier, step_status: StepStatus,
                next_action: NextAction, retry_safe: bool, extra: dict[str, Any]) -> TaskEvent:
    payload: dict[str, Any] = {
        'final': True,
        'step_id': request.step.id,
        'action': request.step.action,
        'application': request.step.application,
        'idempotency_key': request.idempotency_key,
        'risk_tier': tier.value,
        'decision': decision,
        'step_status': step_status.value,
        'next_action': next_action.value,
        'retry_safe': retry_safe,
    }
    payload.update(extra)
    return TaskEvent(task_id=request.task_id, plan_version=request.step.plan_version,
                     kind=final_kind(decision, tier), payload=payload)
