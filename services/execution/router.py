"""Execution router: API -> DOM -> GUI, with reconciliation BEFORE any resend or route switch.

Contract: ``executor.execute(ExecutionRequest)`` (docs/api-contracts.md). The router returns
the last ``ExecutionResult`` plus the ``VerificationResult`` that decided it. It never sets a
task COMPLETED; ``suggested_step_status`` is advisory for the orchestrator (Ramya).

Write algorithm (verify_writes=True, the default and only production mode):
  1. authorize (T0-T3 gate)                       -> NOT_AUTHORIZED, nothing journaled/sent
  2. journal intent with the stable idempotency key -> IDEMPOTENCY_CONFLICT if key reused
     for a different write, or if this write was compensated (undone) earlier
  3. if the key was already dispatched before (retry, restart, earlier escalation):
        reconcile first; VERIFIED -> done, UNKNOWN -> ESCALATED, ABSENT -> may dispatch
  4. for each capable route in order: dispatch ONCE, then reconcile by independent read-back
        VERIFIED -> done
        UNKNOWN  -> ESCALATED (stop: no resend, no route switch)
        ABSENT   -> proven not written. If the outcome was UNCERTAIN and the adapter is natively
                    idempotent, resend the same key on the same route (max_same_route_resends,
                    default 1); otherwise the next route may be tried
  5. no route left -> ROUTES_EXHAUSTED (nothing written, proven by read-back)
  If the journal refuses the DISPATCHED claim (another caller holds this key), nothing is sent:
  one read-back decides VERIFIED, otherwise ESCALATED.

``verify_writes=False`` exists ONLY for the research baseline B4 ("router without
verification"): it trusts adapter outcomes and switches route on any non-SUCCESS. It is
known to duplicate writes (S4) and report false success (S6). Never use it in production.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Sequence

from shared.schemas import ExecutionRequest, ExecutionResult, StepStatus, VerificationResult

from services.recovery.reconcile import reconcile
from services.verifier.calendar_verifier import CalendarVerifier, ExpectedEvent

from .adapters.base import ActionAdapter, AdapterError, ErrorCategory, build_result, is_write, outcome_for_error
from .approvals import ApprovalChecker, AuthorizationDecision, ExecutionPolicy, authorize
from .write_journal import IdempotencyConflict, IntentStatus, WriteIntentJournal

Decision = Literal['VERIFIED', 'ESCALATED', 'ROUTES_EXHAUSTED', 'NOT_AUTHORIZED', 'IDEMPOTENCY_CONFLICT',
                   'INVALID_REQUEST', 'READ_OK', 'READ_FAILED', 'UNVERIFIED_BASELINE']

_SUGGESTED_STATUS: dict[str, StepStatus] = {
    'VERIFIED': StepStatus.VERIFIED,
    'READ_OK': StepStatus.VERIFIED,
    'ESCALATED': StepStatus.UNCERTAIN,
    'UNVERIFIED_BASELINE': StepStatus.UNCERTAIN,
    'ROUTES_EXHAUSTED': StepStatus.FAILED,
    'READ_FAILED': StepStatus.FAILED,
    'NOT_AUTHORIZED': StepStatus.BLOCKED,
    'IDEMPOTENCY_CONFLICT': StepStatus.BLOCKED,
    'INVALID_REQUEST': StepStatus.BLOCKED,
}

_ADAPTER_STATUS = {'SUCCESS': IntentStatus.ADAPTER_SUCCESS, 'FAILED': IntentStatus.ADAPTER_FAILED,
                   'UNCERTAIN': IntentStatus.UNCERTAIN}


@dataclass
class RouteAttempt:
    route: str
    adapter: str
    outcome: str
    verification: str | None = None
    decision: str | None = None
    error_category: str | None = None


@dataclass
class RoutedExecution:
    decision: Decision
    authorization: AuthorizationDecision
    execution: ExecutionResult | None = None
    verification: VerificationResult | None = None
    attempts: list[RouteAttempt] = field(default_factory=list)
    detail: str = ''

    @property
    def suggested_step_status(self) -> StepStatus:
        return _SUGGESTED_STATUS[self.decision]

    @property
    def dispatch_count(self) -> int:
        return len(self.attempts)

    @property
    def route_switches(self) -> int:
        return max(0, len({a.route for a in self.attempts}) - 1)


class ExecutionRouter:
    def __init__(self, adapters: Sequence[ActionAdapter], *, journal: WriteIntentJournal,
                 verifier: CalendarVerifier | None, approvals: ApprovalChecker | None = None,
                 policy: ExecutionPolicy = ExecutionPolicy(), verify_writes: bool = True,
                 max_same_route_resends: int = 1):
        if verify_writes and verifier is None:
            raise ValueError('a verifier is required unless running the B4 no-verification baseline')
        if max_same_route_resends < 0:
            raise ValueError('max_same_route_resends must be >= 0')
        self.max_same_route_resends = max_same_route_resends
        self.adapters = list(adapters)
        self.journal, self.verifier, self.approvals = journal, verifier, approvals
        self.policy, self.verify_writes = policy, verify_writes

    # ---------------------------------------------------------------------------------
    def execute(self, request: ExecutionRequest, *,
                on_attempt: Callable[[RouteAttempt], None] | None = None) -> RoutedExecution:
        """Run one step. ``on_attempt`` (optional) is called after each dispatch has been
        reconciled, e.g. to publish a live event; an exception in it never affects execution."""
        request = ExecutionRequest.model_validate(request.model_dump())  # re-validate at the boundary
        return self._execute(request, on_attempt)

    def _execute(self, request: ExecutionRequest, on_attempt) -> RoutedExecution:
        auth = authorize(request, self.approvals, self.policy)
        if not auth.allowed:
            return RoutedExecution('NOT_AUTHORIZED', auth, detail=auth.reason)
        candidates = [a for a in self.adapters if a.can_handle(request.step)]
        if not candidates:
            return RoutedExecution('INVALID_REQUEST', auth, detail='no adapter can handle this step')
        if not is_write(request.step):
            return self._read(request, auth, candidates, on_attempt)
        return self._write(request, auth, candidates, on_attempt)

    # ---- reads (T0): safe to try the next route ---------------------------------------
    def _read(self, request, auth, candidates, on_attempt=None) -> RoutedExecution:
        out = RoutedExecution('READ_FAILED', auth)
        for adapter in candidates:
            result = self._dispatch(adapter, request)
            self._record(out, RouteAttempt(adapter.route, adapter.name, result.outcome,
                                           error_category=result.evidence.get('error_category')), on_attempt)
            out.execution = result
            if result.outcome == 'SUCCESS':
                out.decision = 'READ_OK'
                return out
        return out

    # ---- writes ----------------------------------------------------------------------
    def _write(self, request, auth, candidates, on_attempt=None) -> RoutedExecution:
        out = RoutedExecution('ROUTES_EXHAUSTED', auth)
        try:
            expected = ExpectedEvent.from_request(request)
        except ValueError as exc:
            out.decision, out.detail = 'INVALID_REQUEST', str(exc)
            return out
        try:
            intent = self.journal.record_intent(request)
        except IdempotencyConflict as exc:
            out.decision, out.detail = 'IDEMPOTENCY_CONFLICT', str(exc)
            return out
        key = request.idempotency_key
        if intent.status == IntentStatus.COMPENSATED:
            # The write was deliberately undone. Re-running the same logical write must not
            # silently recreate it; a new write needs a new idempotency key (and plan step).
            out.decision = 'IDEMPOTENCY_CONFLICT'
            out.detail = 'write with this idempotency key was compensated (undone); use a new key'
            return out

        if not self.verify_writes:
            return self._write_unverified_baseline(request, out, candidates, on_attempt)

        # A previously dispatched write must be reconciled before anything is sent again.
        if intent.status != IntentStatus.INTENDED:
            prior_route = next((h['route'] for h in reversed(intent.history) if h['route']), candidates[0].route)
            prior = build_result(request, prior_route, 'UNCERTAIN', external_id=intent.external_id,
                                 evidence={'reconciling_prior_status': intent.status.value})
            rec = reconcile(prior, expected, self.verifier)
            out.execution, out.verification = prior, rec.verification
            if rec.verified:
                if intent.status != IntentStatus.VERIFIED:
                    self.journal.transition(key, IntentStatus.VERIFIED,
                                            external_id=rec.verification.evidence.get('external_id'),
                                            evidence=rec.verification.evidence)
                out.decision, out.detail = 'VERIFIED', 'already applied; not resent'
                return out
            if rec.must_escalate or intent.status == IntentStatus.VERIFIED:
                if intent.status != IntentStatus.VERIFIED:
                    self.journal.transition(key, IntentStatus.ESCALATED, evidence=rec.verification.evidence)
                out.decision = 'ESCALATED'
                out.detail = ('previously verified write no longer matches' if intent.status == IntentStatus.VERIFIED
                              else 'prior dispatch outcome unknown; not resending')
                return out
            self.journal.transition(key, IntentStatus.ABSENT, evidence=rec.verification.evidence)

        for adapter in candidates:
            resends_left = self.max_same_route_resends if adapter.native_idempotency else 0
            while True:
                try:
                    self.journal.transition(key, IntentStatus.DISPATCHED, route=adapter.route)
                except ValueError as exc:
                    # A durable journal refuses the claim when another caller already holds this
                    # send (compare-and-set) or has closed it. Nothing was sent by us: never send.
                    return self._claimed_elsewhere(request, out, expected, adapter.route, exc)
                result = self._dispatch(adapter, request)
                self.journal.transition(key, _ADAPTER_STATUS[result.outcome], route=adapter.route,
                                        external_id=result.external_id, evidence=result.evidence)
                rec = reconcile(result, expected, self.verifier)
                out.execution, out.verification = result, rec.verification
                self._record(out, RouteAttempt(adapter.route, adapter.name, result.outcome,
                                               rec.verification.status, rec.decision,
                                               result.evidence.get('error_category')), on_attempt)
                if rec.verified:
                    self.journal.transition(key, IntentStatus.VERIFIED, route=adapter.route,
                                            external_id=rec.verification.evidence.get('external_id'),
                                            evidence=rec.verification.evidence)
                    out.decision = 'VERIFIED'
                    return out
                if rec.must_escalate or not rec.may_switch_route:
                    self.journal.transition(key, IntentStatus.ESCALATED, route=adapter.route,
                                            evidence=rec.verification.evidence)
                    out.decision = 'ESCALATED'
                    out.detail = f'{adapter.route} outcome not confirmed: {rec.verification.evidence.get("reason")}'
                    return out
                self.journal.transition(key, IntentStatus.ABSENT, route=adapter.route,
                                        evidence=rec.verification.evidence)
                # Timed out / crashed, yet proven absent: a natively idempotent service may get the
                # SAME key on the SAME route again (a late original would be rejected as a duplicate).
                if result.outcome == 'UNCERTAIN' and resends_left > 0:
                    resends_left -= 1
                    continue
                break
        out.detail = 'every route tried; read-back proves nothing was written'
        return out

    def _claimed_elsewhere(self, request, out, expected, route, exc) -> RoutedExecution:
        """Another caller owns this logical write. Read back once; never dispatch."""
        probe = build_result(request, route, 'UNCERTAIN', evidence={'claimed_elsewhere': True})
        rec = reconcile(probe, expected, self.verifier)
        out.verification = rec.verification
        if rec.verified:
            out.decision, out.detail = 'VERIFIED', 'sent by another caller; verified by read-back; not resent'
        else:
            out.decision = 'ESCALATED'
            out.detail = f'another caller holds this write ({exc}); not resent'
        return out

    def _write_unverified_baseline(self, request, out, candidates, on_attempt=None) -> RoutedExecution:
        """B4 baseline only: trusts adapters, switches route on any non-SUCCESS."""
        key = request.idempotency_key
        for adapter in candidates:
            self.journal.transition(key, IntentStatus.DISPATCHED, route=adapter.route)
            result = self._dispatch(adapter, request)
            self.journal.transition(key, _ADAPTER_STATUS[result.outcome], route=adapter.route,
                                    external_id=result.external_id)
            out.execution = result
            self._record(out, RouteAttempt(adapter.route, adapter.name, result.outcome,
                                           error_category=result.evidence.get('error_category')), on_attempt)
            if result.outcome == 'SUCCESS':
                out.decision, out.detail = 'UNVERIFIED_BASELINE', 'adapter reported success; NOT verified'
                return out
        out.decision = 'ROUTES_EXHAUSTED'
        return out

    @staticmethod
    def _record(out: RoutedExecution, attempt: RouteAttempt,
                on_attempt: Callable[[RouteAttempt], None] | None) -> None:
        out.attempts.append(attempt)
        if on_attempt is not None:
            try:
                on_attempt(attempt)
            except Exception:  # an event sink failure must never interrupt a write in flight
                pass

    def _dispatch(self, adapter: ActionAdapter, request: ExecutionRequest) -> ExecutionResult:
        try:
            return adapter.execute(request)
        except AdapterError as err:
            return build_result(request, adapter.route, outcome_for_error(err),
                                evidence={'adapter': adapter.name, 'error_category': err.category.value,
                                          'detail': str(err)})
        except Exception as exc:  # adapter bug: effect unknown
            return build_result(request, adapter.route, 'UNCERTAIN',
                                evidence={'adapter': adapter.name, 'error_category': ErrorCategory.INTERNAL.value,
                                          'detail': type(exc).__name__})


def summarize(routed: RoutedExecution) -> dict[str, Any]:
    """Compact, log-safe summary (no record contents)."""
    return {'decision': routed.decision, 'suggested_step_status': routed.suggested_step_status.value,
            'authorization': routed.authorization.reason,
            'attempts': [a.__dict__ for a in routed.attempts], 'detail': routed.detail}
