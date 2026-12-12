"""Gateway-triggered dispatch (MOCK testbed only). Owner of the trigger: gateway; of the rules: orchestrator.

After the gateway has accepted a task change (create, a valid approval, RESUME, CORRECT) it can ask the
orchestrator to dispatch the task again. This module only decides WHETHER to call the existing
``store.dispatch(task_id, service=..., user_id=...)`` and serializes those calls per task. It adds no
execution logic: eligibility, approval binding and expiry, pause/stop, risk tiers, idempotency, the
write journal, independent verification and the COMPLETED decision all stay in
``services/orchestrator/dispatch.py`` and ``services/execution/service.py``.

Enabled only when BOTH are true:
  * the platform built an ExecutionService (``ACCESSPILOT_TESTBED_URL`` is set), and
  * ``AUTO_DISPATCH=1`` (default off, so the documented "create does not execute" behaviour stays the
    default until the team decides open item 1 in docs/api-contracts.md).
Otherwise nothing is dispatched: the task keeps its current state (the previous safe behaviour).
"""
from __future__ import annotations

import json
import logging
import threading
from hashlib import sha256
from typing import Any

from services.execution.approvals import ApprovalGrant, InMemoryApprovalLedger, arguments_digest

log = logging.getLogger(__name__)

_STRIPES = 64
_locks = [threading.Lock() for _ in range(_STRIPES)]


def _lock_for(task_id: str) -> threading.Lock:
    """One task is dispatched by one thread at a time in this process (Postgres also row-locks the task)."""
    return _locks[int(sha256(task_id.encode()).hexdigest(), 16) % _STRIPES]


def dispatch_enabled(platform: Any) -> bool:
    return bool(getattr(platform, 'auto_dispatch', False)) and getattr(platform, 'execution_service', None) is not None


def reversible_writes_allowed(service: Any) -> bool:
    """Mirror the execution service's own T1 policy, so the orchestrator never pre-authorizes more than
    execution would. Unknown or missing policy -> False (T1 then needs a grant, as before)."""
    routers = getattr(service, 'routers', None) or {}
    policies = [getattr(router, 'policy', None) for router in routers.values()]
    return bool(policies) and all(getattr(p, 'allow_t1_writes', False) for p in policies)


def dispatch_task(store: Any, service: Any, task_id: str, user_id: str, *, trigger: str) -> Any:
    """Run one ``store.dispatch`` for the task owner. Never raises: a failure leaves the task as the
    orchestrator left it, and is logged without user content. Returns the DispatchReport or None."""
    with _lock_for(task_id):
        try:
            _mirror_approvals(store, service, task_id)
            report = store.dispatch(task_id, service=service, user_id=user_id,
                                    allow_reversible_writes=reversible_writes_allowed(service))
        except Exception as exc:
            log.warning('auto-dispatch failed task_id=%s trigger=%s error=%s', task_id, trigger, type(exc).__name__)
            return None
    log.info('auto-dispatch task_id=%s trigger=%s plan_version=%s dispatched=%d skipped=%d', task_id, trigger,
             report.plan_version, len(report.dispatched), len(report.skipped))
    return report


def _mirror_approvals(store: Any, service: Any, task_id: str) -> None:
    """In-memory mode only: copy this task's recorded approvals into the execution service's in-memory
    grant ledger, exactly as ``services.orchestrator.approvals.record_grant`` does for PostgreSQL.

    The grant carries the approval's own user, step, plan version, action, argument digest and expiry,
    so execution still re-checks all of them and consumes it for a single idempotency key. Rejections
    are not copied; the orchestrator refuses a rejected step before execution is called.
    """
    approvals = getattr(store, 'approvals', None)
    if not isinstance(approvals, dict):
        return  # PostgresTaskStore: the grant is written in the same transaction as the approval
    ledgers = {id(r.approvals): r.approvals for r in getattr(service, 'routers', {}).values()
               if isinstance(getattr(r, 'approvals', None), InMemoryApprovalLedger)}
    if not ledgers:
        return
    for approval in list(approvals.values()):
        if approval.task_id != task_id or not approval.approved:
            continue
        digest = arguments_digest(json.loads(approval.arguments))
        raw = f'{approval.task_id}|{approval.step_id}|{approval.plan_version}|{approval.user_id}|{digest}'
        grant = ApprovalGrant(approval_id=sha256(raw.encode()).hexdigest(), user_id=approval.user_id,
                              task_id=approval.task_id, step_id=approval.step_id,
                              plan_version=approval.plan_version, action=approval.action,
                              arguments_digest=digest, expires_at=approval.expires_at)
        for ledger in ledgers.values():
            ledger.add(grant)  # same id -> same entry; its "used by" record is kept
