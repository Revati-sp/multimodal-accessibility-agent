# Execution, verification and recovery runbook (Disha)

**Status: mock-only.** No live Google Calendar, Playwright or GUI-model execution exists yet.

## Modules

| Path | Purpose |
|---|---|
| `services/execution/adapters/base.py` | `ActionAdapter` (can_handle / execute / read_back / compensate), `ErrorCategory`, `ReadBack` |
| `services/execution/approvals.py` | Deterministic T0–T3 gate; `ApprovalChecker` interface; in-memory ledger (dev only) |
| `services/execution/write_journal.py` | `WriteIntentJournal` interface; in-memory journal (not durable) |
| `services/verifier/calendar_verifier.py` | Independent read-back verifier (`verify(execution, expected)`) |
| `services/recovery/policy.py` | `recovery_decision()` (unchanged from starter) |
| `services/recovery/reconcile.py` | Resend / route switch only if proven ABSENT |
| `testbed/` | Mock portal + calendar REST/UI, scenarios S1–S8 (see `testbed/README.md`) |

## Safety rules implemented

1. **Authorization** (`authorize`): T0 allowed; T1 allowed only when `ExecutionPolicy.allow_t1_writes`;
   T2 needs an unexpired grant bound to task, step, plan version, action and an argument digest,
   usable for one idempotency key only (no replay); T3 is never automated.
   `ExecutionRequest.approved=True` alone never authorizes. A planner cannot down-tier a write
   (effective tier = max(declared, action minimum)).
2. **Journal before write**: `record_intent` stores key + arguments first; reusing a key for a
   different write raises `IdempotencyConflict`.
3. **Adapter outcome ≠ completion**: failures with unknown effect (timeout, crash, internal) are
   `UNCERTAIN`; even `FAILED` must be reconciled because services can error after a partial save (S4).
4. **Verification** reads the authoritative calendar by idempotency key / external id and compares
   title, date, start time and ids. Mismatch, duplicates, id mismatch or an unreachable source give
   `UNKNOWN` (never `ABSENT`) so they cannot trigger a resend.
5. **Reconciliation**: VERIFIED → continue; ABSENT → resend with the same key or switch route;
   UNKNOWN → escalate, no resend, no route switch.

## Interfaces needed from other owners

- **Ramya (orchestrator):** a durable `WriteIntentJournal` (PostgreSQL) and an `ApprovalChecker`
  backed by the real approval ledger. Until then, in-memory versions are used in tests only.
- **Orchestrator** decides task status; this layer never sets a task `COMPLETED`.

## Proposed contract amendments (not applied; need all-four review)

1. `ExecutionRequest.approved: bool` cannot carry a bound approval. Proposal: add
   `approval_id: str | None` so the executor can look up the exact grant.
2. The action allowlist has no `delete_calendar_event`; compensation therefore stays internal to
   recovery and is not a plannable step.

## Tests

```bash
PYTHONPATH=. pytest -q tests/execution tests/verifier tests/testbed
```
