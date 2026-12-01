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

Concurrency: calls with the same idempotency key are serialized for the whole step, so a second
caller reconciles instead of sending again. In one process this is a local lock; across
processes pass ``key_lock=PostgresAdvisoryKeyLock(dsn)`` (see ``locks.py``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from shared.schemas import (ExecutionRequest, ExecutionResult, RiskTier, StepStatus, TaskEvent, TaskStep,
                            VerificationResult)

from services.recovery.compensate import compensate_write
from services.verifier.calendar_verifier import ExpectedEvent

from .adapters.base import ActionAdapter
from .approvals import arguments_digest, authorize, effective_tier
from .locks import InProcessKeyLocks, KeyLock
from .events import EventSink, NextAction, attempt_event, final_event, reconcile_event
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


@dataclass
class ReconcileReport:
    """Result of handing an already-issued write back to execution (pause, stop, correction).

    ``result``:
      NOTHING_SENT        no journaled intent: the write was never sent
      VERIFIED            the write is there and matches (it landed)
      ABSENT              proven not written: a re-run with the same key is safe
      UNKNOWN             could not be confirmed: do not resend; escalate
      COMPENSATED         an obsolete verified write was undone and the undo was confirmed
      ALREADY_COMPENSATED it was undone earlier
      UNDO_UNKNOWN        undo was attempted but its outcome is unknown: escalate
      NOT_UNDONE          not undone (no undo route, tier needs approval, or not proven ours)
    """

    task_id: str
    step_id: str
    idempotency_key: str
    result: str
    detail: str = ''
    verification: VerificationResult | None = None
    compensation: Any = None  # CompensationResult with before/after evidence, when an undo ran


class ExecutionService:
    def __init__(self, routers: Mapping[str, ExecutionRouter], sink: EventSink | None = None, *,
                 lock_stripes: int = 64, key_lock: KeyLock | None = None):
        """``key_lock`` serializes work per idempotency key. Default: this process only. With
        several processes, pass ``PostgresAdvisoryKeyLock`` (``factory`` does this when
        DATABASE_URL is set)."""
        if not routers:
            raise ValueError('at least one application router is required')
        allowed = set(TaskStep.model_fields['application'].annotation.__args__)
        unknown = set(routers) - allowed
        if unknown:
            raise ValueError(f'unknown applications {sorted(unknown)}; allowed: {sorted(allowed)}')
        self.routers = dict(routers)
        self.sink = sink
        self._lock_for = key_lock or InProcessKeyLocks(lock_stripes)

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
            try:
                with self._lock_for(str(request.step.arguments.get('idempotency_key', ''))):
                    outcome = self._verify_step(request, router)
            except Exception as exc:
                outcome = self._internal_error(request, exc)
        else:
            counter = [0]

            def on_attempt(attempt: RouteAttempt) -> None:
                counter[0] += 1
                emit(attempt_event(request, attempt, counter[0]))

            try:
                with self._lock_for(request.idempotency_key):
                    routed = router.execute(request, on_attempt=on_attempt)
                outcome = self._from_routed(request, routed)
            except Exception as exc:  # e.g. journal database down mid-step: effect unknown
                outcome = self._internal_error(request, exc)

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

    # ---- hand-back from the orchestrator (pause / stop / correction) -----------------------
    def reconcile_write(self, task_id: str, step: TaskStep, idempotency_key: str) -> ReconcileReport:
        """Find out what happened to an issued write. Read-only: never sends, never undoes.

        Waits for an in-flight ``execute`` of the same key in this process to finish first.
        """
        report = self._guarded(task_id, step, idempotency_key, self._reconcile_locked)
        self._emit_reconcile(task_id, step, report)
        return report

    def undo_obsolete_write(self, task_id: str, step: TaskStep, idempotency_key: str) -> ReconcileReport:
        """Undo a VERIFIED write that a correction made obsolete (scoped compensation).

        Only an independently VERIFIED write of tier T0/T1 is undone automatically; anything
        unconfirmed is only reconciled (never undone blindly), and T2+ undo needs approval.
        """
        report = self._guarded(task_id, step, idempotency_key, self._undo_locked)
        self._emit_reconcile(task_id, step, report)
        return report

    def _guarded(self, task_id, step, key, body) -> ReconcileReport:
        if step.action not in ('create_calendar_event', 'update_calendar_event'):
            return ReconcileReport(task_id, step.id, key, 'NOTHING_SENT', 'not a write step')
        router = self.routers.get(step.application)
        if router is None:
            return ReconcileReport(task_id, step.id, key, 'UNKNOWN', f'no router for {step.application!r}')
        try:
            with self._lock_for(key):
                return body(task_id, step, key, router)
        except Exception as exc:
            return ReconcileReport(task_id, step.id, key, 'UNKNOWN', f'reconcile error ({type(exc).__name__})')

    def _reconcile_locked(self, task_id, step, key, router) -> ReconcileReport:
        intent = router.journal.get(key)
        if intent is None:
            return ReconcileReport(task_id, step.id, key, 'NOTHING_SENT', 'no journaled intent; never sent')
        if intent.status == IntentStatus.COMPENSATED:
            return ReconcileReport(task_id, step.id, key, 'ALREADY_COMPENSATED', 'write was undone earlier')
        probe = ExecutionRequest(task_id=task_id, idempotency_key=f'reconcile:{key}', step=TaskStep(
            id=step.id, plan_version=step.plan_version, action='verify_calendar_event',
            application=step.application, arguments={'idempotency_key': key}, risk_tier=RiskTier.T0))
        checked = self._verify_step(probe, router)
        result = {'VERIFIED': 'VERIFIED', 'ABSENT': 'ABSENT'}.get(checked.decision, 'UNKNOWN')
        return ReconcileReport(task_id, step.id, key, result, checked.detail, checked.verification)

    def _undo_locked(self, task_id, step, key, router) -> ReconcileReport:
        checked = self._reconcile_locked(task_id, step, key, router)
        if checked.result != 'VERIFIED':
            if checked.result in ('ABSENT', 'NOTHING_SENT', 'ALREADY_COMPENSATED'):
                return checked  # nothing of ours is there to undo
            return ReconcileReport(task_id, step.id, key, 'NOT_UNDONE',
                                   f'not undone: write not confirmed ({checked.detail})', checked.verification)
        intent = router.journal.get(key)
        write_step = TaskStep(id=intent.step_id, plan_version=intent.plan_version, action=intent.action,
                              application=intent.application, arguments=intent.arguments,
                              risk_tier=step.risk_tier)
        write_request = ExecutionRequest(task_id=task_id, step=write_step, idempotency_key=key)
        tier = effective_tier(write_request)
        if tier not in (RiskTier.T0, RiskTier.T1):
            return ReconcileReport(task_id, step.id, key, 'NOT_UNDONE',
                                   f'{tier.value} write: undo needs the user\'s approval', checked.verification)
        adapter = _undo_adapter(router, write_step)
        if adapter is None:
            return ReconcileReport(task_id, step.id, key, 'NOT_UNDONE', 'no route supports undo',
                                   checked.verification)
        before = next((h['evidence'] for h in reversed(intent.history) if h['evidence'].get('before')), {})
        execution = ExecutionResult(task_id=task_id, step_id=intent.step_id, plan_version=intent.plan_version,
                                    route=adapter.route, outcome='SUCCESS', idempotency_key=key,
                                    external_id=intent.external_id, evidence=dict(before))
        undo = compensate_write(adapter, write_request, execution, router.journal)
        if undo.succeeded:
            result = 'COMPENSATED'
        elif undo.attempted:
            result = 'UNDO_UNKNOWN'  # never assume an undo worked
        else:
            result = 'NOT_UNDONE'
        return ReconcileReport(task_id, step.id, key, result, undo.detail, checked.verification, undo)

    def _emit_reconcile(self, task_id: str, step: TaskStep, report: ReconcileReport) -> None:
        if self.sink is None:
            return
        try:
            self.sink.publish(reconcile_event(task_id, step.plan_version, {
                'step_id': step.id, 'idempotency_key': report.idempotency_key,
                'result': report.result, 'detail': report.detail}))
        except Exception:
            pass  # the report is returned to the caller either way

    def _internal_error(self, request: ExecutionRequest, exc: Exception) -> StepOutcome:
        """Unexpected failure inside execution. A write may or may not have happened, so this is
        never FAILED (which would invite a resend): it is ESCALATED, and a later re-run with the
        same key reconciles first."""
        tier = effective_tier(request)
        return StepOutcome(
            task_id=request.task_id, step_id=request.step.id, plan_version=request.step.plan_version,
            action=request.step.action, idempotency_key=request.idempotency_key, decision='ESCALATED',
            step_status=_STEP_STATUS['ESCALATED'], next_action=_next_action('ESCALATED', tier),
            retry_safe=False, risk_tier=tier,
            detail=f'execution error ({type(exc).__name__}); outcome unknown, not resent')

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



def _undo_adapter(router: ExecutionRouter, step: TaskStep) -> ActionAdapter | None:
    """First capable route that implements a scoped undo (the API route for the calendars)."""
    for adapter in router.adapters:
        if adapter.can_handle(step) and type(adapter).compensate is not ActionAdapter.compensate:
            return adapter
    return None


def orchestrator_reconcile_callback(service: ExecutionService,
                                    key_for: Callable[[str, TaskStep], str] | None = None
                                    ) -> Callable[[str, TaskStep, int], ReconcileReport]:
    """The ``reconcile`` callback for the orchestrator's ``interrupt`` (Ramya).

    Called as ``reconcile(task_id, step, plan_version)`` with the step as it was dispatched:
      * a VERIFIED write that a correction invalidated -> ``undo_obsolete_write`` (scoped undo)
      * anything else (a RUNNING write on pause/stop/correct) -> ``reconcile_write`` (check only;
        a pause must never delete an event the user still wants)
    ``key_for(task_id, step)`` must return the key the write was dispatched with; default: the
    orchestrator's ``idempotency_key``.
    """
    if key_for is None:
        from services.orchestrator.dispatch import idempotency_key as key_for

    def reconcile(task_id: str, step: TaskStep, plan_version: int) -> ReconcileReport:
        key = key_for(task_id, step)
        if step.status == StepStatus.VERIFIED:
            return service.undo_obsolete_write(task_id, step, key)
        return service.reconcile_write(task_id, step, key)

    return reconcile


def _next_action(decision: str, tier: RiskTier) -> NextAction:
    if decision == 'NOT_AUTHORIZED':
        return NextAction.HUMAN_TAKEOVER if tier == RiskTier.T3 else NextAction.REQUEST_APPROVAL
    return _NEXT_ACTION[decision]
