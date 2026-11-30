"""Execution service: the single entry point the orchestrator calls to run one plan step.

    service = ExecutionService({'student_portal': router, 'mock_calendar': router}, sink)
    outcome = service.execute(execution_request)   # -> StepOutcome; events go to ``sink``

What it does, per step (all decisions are deterministic; no LLM is involved here):

* ``read_deadline`` / ``read_calendar_event`` / ``create_calendar_event`` /
  ``update_calendar_event``: delegated to the ``ExecutionRouter`` for the step's application
  (authorize -> journal -> dispatch once -> independent read-back -> maybe resend/switch).
* ``verify_calendar_event``: a read-only independent check of an earlier write, identified by
  ``arguments.idempotency_key``. Expected fields come from that write's journal entry, or, if
  the journal has no entry (e.g. after a restart with the in-memory journal), from
  ``arguments.title`` / ``date`` / ``start_time`` of the verify step.

It returns a ``StepOutcome`` and publishes ``TaskEvent``s (see ``events.py``). It never sets
a task COMPLETED: ``step_status`` and ``next_action`` are advice for the orchestrator.

Concurrency: two calls with the same idempotency key in one process are serialized, so the
second one reconciles instead of dispatching again. Across processes this needs the durable
journal to claim a key atomically (INTENDED -> DISPATCHED compare-and-set); see the runbook.
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping

from shared.schemas import (ExecutionRequest, ExecutionResult, RiskTier, StepStatus, TaskEvent, TaskStep,
                            VerificationResult)

from services.verifier.calendar_verifier import ExpectedEvent

from .approvals import arguments_digest, authorize, effective_tier
from .events import EventSink, NextAction, attempt_event, final_event
from .router import ExecutionRouter, RouteAttempt, RoutedExecution
from .write_journal import IntentStatus

_STEP_STATUS: dict[str, StepStatus] = {
    'VERIFIED': StepStatus.VERIFIED,
    'READ_OK': StepStatus.VERIFIED,
    'ESCALATED': StepStatus.UNCERTAIN,
    'UNVERIFIED_BASELINE': StepStatus.UNCERTAIN,
    'ROUTES_EXHAUSTED': StepStatus.FAILED,
    'READ_FAILED': StepStatus.FAILED,
    'ABSENT': StepStatus.FAILED,
    'NOT_AUTHORIZED': StepStatus.BLOCKED,
    'IDEMPOTENCY_CONFLICT': StepStatus.BLOCKED,
    'INVALID_REQUEST': StepStatus.BLOCKED,
}

_NEXT_ACTION: dict[str, NextAction] = {
    'VERIFIED': NextAction.CONTINUE,
    'READ_OK': NextAction.CONTINUE,
    'ESCALATED': NextAction.ESCALATE_TO_HUMAN,
    'UNVERIFIED_BASELINE': NextAction.ESCALATE_TO_HUMAN,
    'ROUTES_EXHAUSTED': NextAction.RETRY_OR_REPLAN,
    'READ_FAILED': NextAction.RETRY_OR_REPLAN,
    'ABSENT': NextAction.RETRY_OR_REPLAN,
    'IDEMPOTENCY_CONFLICT': NextAction.FIX_REQUEST,
    'INVALID_REQUEST': NextAction.FIX_REQUEST,
    # NOT_AUTHORIZED depends on the tier (see _next_action)
}

_DEFAULT_DETAIL = {
    'VERIFIED': 'independent read-back matches the write',
    'READ_OK': 'read succeeded',
    'READ_FAILED': 'no route could read this',
}

# "retry_safe" = re-running this request with the SAME key may dispatch again and is proven not
# to duplicate (nothing was written). It is False when re-running is pointless (VERIFIED) or
# could be unsafe/needs something first (UNKNOWN, approval, malformed request).
_RETRY_SAFE = frozenset({NextAction.RETRY_OR_REPLAN})


@dataclass
class StepOutcome:
    """Result of one ``ExecutionService.execute`` call."""

    task_id: str
    step_id: str
    plan_version: int
    action: str
    idempotency_key: str
    decision: str
    step_status: StepStatus
    next_action: NextAction
    retry_safe: bool
    risk_tier: RiskTier
    detail: str = ''
    execution: ExecutionResult | None = None        # last adapter result (holds read data, e.g. deadline)
    verification: VerificationResult | None = None  # independent read-back that decided the outcome
    routed: RoutedExecution | None = None           # full router record (None for verify steps)
    events: list[TaskEvent] = field(default_factory=list)
    publish_failures: int = 0                       # events the sink refused (they are still in .events)


class ExecutionService:
    def __init__(self, routers: Mapping[str, ExecutionRouter], sink: EventSink | None = None, *,
                 lock_stripes: int = 64):
        if not routers:
            raise ValueError('at least one application router is required')
        allowed = set(TaskStep.model_fields['application'].annotation.__args__)
        unknown = set(routers) - allowed
        if unknown:
            raise ValueError(f'unknown applications {sorted(unknown)}; allowed: {sorted(allowed)}')
        if lock_stripes < 1:
            raise ValueError('lock_stripes must be >= 1')
        self.routers = dict(routers)
        self.sink = sink
        self._locks = [threading.Lock() for _ in range(lock_stripes)]

    # ------------------------------------------------------------------------------------
    def execute(self, request: ExecutionRequest | Mapping[str, Any]) -> StepOutcome:
        """Run one step. Raises ``pydantic.ValidationError`` if ``request`` violates the schema."""
        data = request.model_dump() if isinstance(request, ExecutionRequest) else dict(request)
        request = ExecutionRequest.model_validate(data)
        events: list[TaskEvent] = []
        failures = [0]

        def emit(event: TaskEvent) -> None:
            events.append(event)
            if self.sink is None:
                return
            try:
                self.sink.publish(event)
            except Exception:  # a sink outage must not change or repeat the external effect
                failures[0] += 1

        router = self.routers.get(request.step.application)
        if router is None:
            outcome = self._blocked(request, 'INVALID_REQUEST', effective_tier(request),
                                    f'no router configured for application {request.step.application!r}')
        elif request.step.action == 'verify_calendar_event':
            with self._lock_for(str(request.step.arguments.get('idempotency_key', ''))):
                outcome = self._verify_step(request, router)
        else:
            counter = [0]

            def on_attempt(attempt: RouteAttempt) -> None:
                counter[0] += 1
                emit(attempt_event(request, attempt, counter[0]))

            with self._lock_for(request.idempotency_key):
                routed = router.execute(request, on_attempt=on_attempt)
            outcome = self._from_routed(request, routed)

        emit(self._final_event(request, outcome))
        outcome.events, outcome.publish_failures = events, failures[0]
        return outcome

    # ---- router-backed steps -----------------------------------------------------------
    def _from_routed(self, request: ExecutionRequest, routed: RoutedExecution) -> StepOutcome:
        tier = routed.authorization.tier
        next_action = _next_action(routed.decision, tier)
        return StepOutcome(
            task_id=request.task_id, step_id=request.step.id, plan_version=request.step.plan_version,
            action=request.step.action, idempotency_key=request.idempotency_key,
            decision=routed.decision, step_status=_STEP_STATUS[routed.decision], next_action=next_action,
            retry_safe=next_action in _RETRY_SAFE, risk_tier=tier,
            detail=routed.detail or _DEFAULT_DETAIL.get(routed.decision, ''),
            execution=routed.execution, verification=routed.verification, routed=routed)

    # ---- verify_calendar_event ----------------------------------------------------------
    def _verify_step(self, request: ExecutionRequest, router: ExecutionRouter) -> StepOutcome:
        auth = authorize(request, router.approvals, router.policy)
        if not auth.allowed:
            return self._blocked(request, 'NOT_AUTHORIZED', auth.tier, auth.reason)
        if router.verifier is None:
            return self._blocked(request, 'INVALID_REQUEST', auth.tier, 'no verifier configured for this application')
        args = request.step.arguments
        key = args.get('idempotency_key')
        if not isinstance(key, str) or len(key) < 8:
            return self._blocked(request, 'INVALID_REQUEST', auth.tier,
                                 'verify_calendar_event needs arguments.idempotency_key of the write it checks')

        intent = router.journal.get(key)
        if intent is not None:
            if intent.task_id != request.task_id:
                return self._blocked(request, 'INVALID_REQUEST', auth.tier, 'that write belongs to a different task')
            if intent.application != request.step.application:
                return self._blocked(request, 'INVALID_REQUEST', auth.tier,
                                     f'that write targeted {intent.application!r}, not {request.step.application!r}')
            write_step = TaskStep(id=intent.step_id, plan_version=intent.plan_version, action=intent.action,
                                  application=intent.application, arguments=intent.arguments)
            external_id = intent.external_id
            route = next((h['route'] for h in reversed(intent.history) if h['route']), 'API')
        else:  # no journal entry: expectation must come from the verify step itself (create only)
            write_step = TaskStep(id=request.step.id, plan_version=request.step.plan_version,
                                  action='create_calendar_event', application=request.step.application,
                                  arguments={k: args[k] for k in ('title', 'date', 'start_time') if args.get(k)})
            external_id = args.get('event_id')
            route = 'API'
        try:
            expected = ExpectedEvent.from_request(
                ExecutionRequest(task_id=request.task_id, step=write_step, idempotency_key=key))
        except ValueError as exc:
            return self._blocked(request, 'INVALID_REQUEST', auth.tier, str(exc))

        # Synthetic "what happened" record for the verifier: outcome unknown, ids from the journal.
        probe = ExecutionResult(task_id=request.task_id, step_id=request.step.id,
                                plan_version=request.step.plan_version, route=route, outcome='UNCERTAIN',
                                idempotency_key=key, external_id=external_id,
                                evidence={'verify_step': True})
        verification = router.verifier.verify(probe, expected)
        status = intent.status if intent is not None else None

        if verification.status == 'VERIFIED':
            decision, detail = 'VERIFIED', 'independent read-back matches the write'
            if status is not None and status not in (IntentStatus.VERIFIED, IntentStatus.COMPENSATED):
                router.journal.transition(key, IntentStatus.VERIFIED,
                                          external_id=verification.evidence.get('external_id'),
                                          evidence=verification.evidence)
            if status == IntentStatus.COMPENSATED:
                decision, detail = 'ESCALATED', 'write was undone but the event is present again'
        elif verification.status == 'ABSENT':
            decision, detail = 'ABSENT', 'read-back proves the write is not there'
            if status == IntentStatus.VERIFIED:
                decision, detail = 'ESCALATED', 'previously verified event is no longer present'
        else:
            decision = 'ESCALATED'
            detail = f'outcome not confirmed: {verification.evidence.get("reason")}'

        next_action = _next_action(decision, auth.tier)
        if decision == 'ABSENT' and status == IntentStatus.COMPENSATED:
            next_action, detail = NextAction.REPLAN, 'write was deliberately undone (compensated)'
        return StepOutcome(
            task_id=request.task_id, step_id=request.step.id, plan_version=request.step.plan_version,
            action=request.step.action, idempotency_key=request.idempotency_key, decision=decision,
            step_status=_STEP_STATUS[decision], next_action=next_action,
            retry_safe=next_action in _RETRY_SAFE, risk_tier=auth.tier, detail=detail,
            verification=verification)

    # ---- helpers --------------------------------------------------------------------------
    def _blocked(self, request: ExecutionRequest, decision: str, tier: RiskTier, detail: str) -> StepOutcome:
        next_action = _next_action(decision, tier)
        return StepOutcome(
            task_id=request.task_id, step_id=request.step.id, plan_version=request.step.plan_version,
            action=request.step.action, idempotency_key=request.idempotency_key, decision=decision,
            step_status=_STEP_STATUS[decision], next_action=next_action,
            retry_safe=next_action in _RETRY_SAFE, risk_tier=tier, detail=detail)

    @staticmethod
    def _final_event(request: ExecutionRequest, outcome: StepOutcome) -> TaskEvent:
        attempts = outcome.routed.attempts if outcome.routed is not None else []
        verification = outcome.verification
        evidence = verification.evidence if verification is not None else {}
        extra: dict[str, Any] = {
            'route': attempts[-1].route if attempts else None,
            'routes_tried': list(dict.fromkeys(a.route for a in attempts)),
            'dispatch_count': len(attempts),
            'verification': verification.status if verification is not None else None,
            'reason': evidence.get('reason'),
            'external_id': evidence.get('external_id') or (outcome.execution.external_id
                                                           if outcome.execution is not None else None),
            'detail': outcome.detail,
        }
        if outcome.decision == 'NOT_AUTHORIZED':
            extra['arguments_digest'] = arguments_digest(request.step.arguments)  # what a grant must bind
        return final_event(request, decision=outcome.decision, tier=outcome.risk_tier,
                           step_status=outcome.step_status, next_action=outcome.next_action,
                           retry_safe=outcome.retry_safe, extra=extra)

    def _lock_for(self, key: str) -> threading.Lock:
        digest = hashlib.sha256(key.encode()).digest()
        return self._locks[int.from_bytes(digest[:4], 'big') % len(self._locks)]


def _next_action(decision: str, tier: RiskTier) -> NextAction:
    if decision == 'NOT_AUTHORIZED':
        return NextAction.HUMAN_TAKEOVER if tier == RiskTier.T3 else NextAction.REQUEST_APPROVAL
    return _NEXT_ACTION[decision]
