"""Deterministic authorization gate for execution requests (risk tiers T0-T3).

Rules (docs/state-and-safety.md):
  T0 read-only            -> allowed
  T1 reversible test write -> allowed only if ExecutionPolicy permits, else needs a grant
  T2 consequential         -> needs a bound, unexpired, single-use approval grant
  T3 credentials/CAPTCHA/payment -> never automated; human takeover only

``ExecutionRequest.approved`` is a client-supplied boolean and is NEVER sufficient on its
own: a grant must bind task id, step id, plan version, action and the exact arguments.

The tier is not taken purely from the planner (an LLM suggestion): a step's effective tier
is the higher of its declared tier and the minimum tier for its action.

The approval ledger itself (who approved, persistence) belongs to the orchestrator/gateway.
This module only defines the ``ApprovalChecker`` interface it must satisfy, plus an
in-memory ledger for tests and offline development.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from shared.schemas import ExecutionRequest, RiskTier

_TIER_ORDER = {RiskTier.T0: 0, RiskTier.T1: 1, RiskTier.T2: 2, RiskTier.T3: 3}

# Minimum tier per allowlisted action. A planner cannot down-tier a write to T0.
MIN_TIER_BY_ACTION: dict[str, RiskTier] = {
    'read_deadline': RiskTier.T0,
    'read_calendar_event': RiskTier.T0,
    'verify_calendar_event': RiskTier.T0,
    'create_calendar_event': RiskTier.T1,
    'update_calendar_event': RiskTier.T1,
}


def effective_tier(request: ExecutionRequest) -> RiskTier:
    declared = request.step.risk_tier
    minimum = MIN_TIER_BY_ACTION.get(request.step.action, RiskTier.T3)  # unknown action: most restrictive
    return declared if _TIER_ORDER[declared] >= _TIER_ORDER[minimum] else minimum


def arguments_digest(arguments: dict[str, Any]) -> str:
    """Stable digest of the exact action arguments an approval was granted for."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class ApprovalGrant:
    approval_id: str
    user_id: str
    task_id: str
    step_id: str
    plan_version: int
    action: str
    arguments_digest: str
    expires_at: datetime


class ApprovalChecker(Protocol):
    """Interface the orchestrator/gateway approval ledger must implement."""

    def grants_for(self, *, task_id: str, step_id: str, plan_version: int) -> list[ApprovalGrant]:
        ...

    def consume(self, approval_id: str, idempotency_key: str) -> bool:
        """Mark a grant used for one logical write.

        Returns True if unused, or already used by this same idempotency key (a retry of
        the same logical write). Returns False if it was used for a different write (replay).
        """
        ...


class InMemoryApprovalLedger:
    """TEST/DEV ONLY. Not a production approval service; no authentication."""

    def __init__(self) -> None:
        self._grants: dict[str, ApprovalGrant] = {}
        self._used_by: dict[str, str] = {}

    def add(self, grant: ApprovalGrant) -> None:
        self._grants[grant.approval_id] = grant

    def grants_for(self, *, task_id: str, step_id: str, plan_version: int) -> list[ApprovalGrant]:
        return [g for g in self._grants.values()
                if g.task_id == task_id and g.step_id == step_id and g.plan_version == plan_version]

    def consume(self, approval_id: str, idempotency_key: str) -> bool:
        used = self._used_by.get(approval_id)
        if used is None:
            self._used_by[approval_id] = idempotency_key
            return True
        return used == idempotency_key


@dataclass(frozen=True)
class ExecutionPolicy:
    """Project policy. T1 auto-allow is only for the dedicated mock/test calendar."""

    allow_t1_writes: bool = True


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    tier: RiskTier
    reason: str
    approval_id: str | None = None


def authorize(
    request: ExecutionRequest,
    checker: ApprovalChecker | None,
    policy: ExecutionPolicy = ExecutionPolicy(),
    *,
    now: datetime | None = None,
) -> AuthorizationDecision:
    tier = effective_tier(request)
    if tier == RiskTier.T3:
        return AuthorizationDecision(False, tier, 'T3 requires direct human control; never automated')
    if tier == RiskTier.T0:
        return AuthorizationDecision(True, tier, 'T0 read-only')
    if tier == RiskTier.T1 and policy.allow_t1_writes:
        return AuthorizationDecision(True, tier, 'T1 reversible test write permitted by policy')

    # T2, or T1 when policy does not auto-allow: a bound grant is required.
    if checker is None:
        return AuthorizationDecision(False, tier, f'{tier.value} requires a bound approval; no ledger configured')
    now = now or datetime.now(timezone.utc)
    step = request.step
    digest = arguments_digest(step.arguments)
    for grant in checker.grants_for(task_id=request.task_id, step_id=step.id, plan_version=step.plan_version):
        if grant.action != step.action or grant.arguments_digest != digest:
            continue
        if grant.expires_at <= now:
            continue
        if not checker.consume(grant.approval_id, request.idempotency_key):
            return AuthorizationDecision(False, tier, 'approval already used for a different write (replay)',
                                         grant.approval_id)
        return AuthorizationDecision(True, tier, 'bound approval grant', grant.approval_id)
    return AuthorizationDecision(
        False, tier,
        f'{tier.value} requires an unexpired approval bound to task/step/plan_version/arguments; '
        'client approved flag alone is insufficient')
