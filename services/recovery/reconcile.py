"""Reconcile a write whose outcome is not yet verified, before any resend or route switch.

Uncertain-write protocol (docs/state-and-safety.md):
  found & matches  -> VERIFIED: continue, no resend
  proven absent    -> resend allowed, only with the SAME idempotency key
  unknown          -> ESCALATE: stop, explain, never resend or switch route

A route switch (API -> DOM -> GUI) for a write is only allowed after the write has been
proven ABSENT by an authoritative read; otherwise the original write may already exist and
a different route (which cannot share the API's idempotency guarantees) could duplicate it.
"""
from __future__ import annotations

from dataclasses import dataclass

from shared.schemas import ExecutionResult, VerificationResult

from services.verifier.calendar_verifier import CalendarVerifier, ExpectedEvent

from .policy import recovery_decision


@dataclass(frozen=True)
class Reconciliation:
    decision: str                   # value from recovery_decision()
    verification: VerificationResult
    may_resend_same_key: bool
    may_switch_route: bool

    @property
    def verified(self) -> bool:
        return self.verification.status == 'VERIFIED'

    @property
    def must_escalate(self) -> bool:
        return self.decision == 'ESCALATE_NO_RETRY'


def reconcile(execution: ExecutionResult, expected: ExpectedEvent, verifier: CalendarVerifier) -> Reconciliation:
    verification = verifier.verify(execution, expected)
    decision = recovery_decision(execution, verification)
    proven_absent = verification.status == 'ABSENT'
    return Reconciliation(decision=decision, verification=verification,
                          may_resend_same_key=proven_absent, may_switch_route=proven_absent)
