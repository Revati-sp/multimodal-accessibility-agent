"""Write-intent journal: persist intent + stable idempotency key BEFORE any external write.

Uncertain-write protocol step 1 (docs/state-and-safety.md). The durable PostgreSQL journal
belongs to the orchestrator and runs on the gateway's DB infrastructure; this module defines the
``WriteIntentJournal`` interface the executor needs and an in-memory implementation for
tests and offline development. The in-memory version does NOT survive restart.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol

from shared.schemas import ExecutionRequest

from .approvals import arguments_digest


class IntentStatus(str, Enum):
    INTENDED = 'INTENDED'          # journaled, not yet sent
    DISPATCHED = 'DISPATCHED'      # sent to a route; outcome pending
    ADAPTER_SUCCESS = 'ADAPTER_SUCCESS'
    ADAPTER_FAILED = 'ADAPTER_FAILED'
    UNCERTAIN = 'UNCERTAIN'
    VERIFIED = 'VERIFIED'
    ABSENT = 'ABSENT'
    ESCALATED = 'ESCALATED'
    COMPENSATED = 'COMPENSATED'

# ESCALATED is deliberately not terminal: after a human resolves it, a fresh reconciliation
# may prove the write ABSENT and allow a same-key resend.
TERMINAL_STATUSES = frozenset({IntentStatus.VERIFIED, IntentStatus.COMPENSATED})


class IdempotencyConflict(ValueError):
    """Same idempotency key reused for a different logical write."""


@dataclass
class WriteIntent:
    idempotency_key: str
    task_id: str
    step_id: str
    plan_version: int
    action: str
    application: str
    arguments: dict[str, Any]
    arguments_digest: str
    status: IntentStatus = IntentStatus.INTENDED
    external_id: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def dispatch_count(self) -> int:
        return sum(1 for h in self.history if h['status'] == IntentStatus.DISPATCHED.value)


class WriteIntentJournal(Protocol):
    def record_intent(self, request: ExecutionRequest) -> WriteIntent: ...
    def get(self, idempotency_key: str) -> WriteIntent | None: ...
    def transition(self, idempotency_key: str, status: IntentStatus, *,
                   route: str | None = None, external_id: str | None = None,
                   evidence: dict[str, Any] | None = None) -> WriteIntent: ...


class InMemoryWriteJournal:
    """TEST/DEV ONLY: not durable across restart."""

    def __init__(self) -> None:
        self._intents: dict[str, WriteIntent] = {}

    def record_intent(self, request: ExecutionRequest) -> WriteIntent:
        step = request.step
        digest = arguments_digest(step.arguments)
        existing = self._intents.get(request.idempotency_key)
        if existing is not None:
            same = (existing.task_id, existing.step_id, existing.action, existing.arguments_digest) == \
                   (request.task_id, step.id, step.action, digest)
            if not same:
                raise IdempotencyConflict(
                    f'idempotency key {request.idempotency_key!r} already journaled for a different write')
            return existing
        intent = WriteIntent(
            idempotency_key=request.idempotency_key, task_id=request.task_id, step_id=step.id,
            plan_version=step.plan_version, action=step.action, application=step.application,
            arguments=dict(step.arguments), arguments_digest=digest)
        intent.history.append(_entry(IntentStatus.INTENDED, None, None))
        self._intents[request.idempotency_key] = intent
        return intent

    def get(self, idempotency_key: str) -> WriteIntent | None:
        return self._intents.get(idempotency_key)

    def transition(self, idempotency_key: str, status: IntentStatus, *,
                   route: str | None = None, external_id: str | None = None,
                   evidence: dict[str, Any] | None = None) -> WriteIntent:
        intent = self._intents[idempotency_key]
        undo_of_verified = intent.status == IntentStatus.VERIFIED and status == IntentStatus.COMPENSATED
        if intent.status in TERMINAL_STATUSES and status != intent.status and not undo_of_verified:
            raise ValueError(f'intent {idempotency_key!r} is terminal ({intent.status.value})')
        intent.status = status
        if external_id:
            intent.external_id = external_id
        intent.history.append(_entry(status, route, evidence))
        return intent

    def all(self) -> list[WriteIntent]:
        return list(self._intents.values())


def _entry(status: IntentStatus, route: str | None, evidence: dict[str, Any] | None) -> dict[str, Any]:
    return {'status': status.value, 'route': route, 'at': datetime.now(timezone.utc).isoformat(),
            'evidence': dict(evidence or {})}
