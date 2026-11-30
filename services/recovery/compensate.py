"""Scoped, explicit compensation for known reversible calendar writes.

This is NOT a rollback guarantee. It is only invoked deliberately by the orchestrator (e.g.
after a correction makes an earlier verified event obsolete); it never runs automatically.
The adapter undoes only the record carrying this write's idempotency key (create) or
restores the captured before-state (update), and reports before/after evidence. A result of
``succeeded=None`` means the undo outcome is unknown and must be reconciled, not assumed.
"""
from __future__ import annotations

from shared.schemas import ExecutionRequest, ExecutionResult

from services.execution.adapters.base import ActionAdapter, CompensationResult, is_write
from services.execution.write_journal import IntentStatus, WriteIntentJournal


def compensate_write(adapter: ActionAdapter, request: ExecutionRequest, execution: ExecutionResult,
                     journal: WriteIntentJournal | None = None) -> CompensationResult:
    if not is_write(request.step):
        return CompensationResult(False, None, detail='read steps have no side effect to compensate')
    result = adapter.compensate(request, execution)
    if journal is not None and journal.get(request.idempotency_key) is not None and result.attempted:
        if result.succeeded:
            journal.transition(request.idempotency_key, IntentStatus.COMPENSATED, route=adapter.route,
                               evidence={'before': result.before, 'after': result.after, 'detail': result.detail})
    return result
