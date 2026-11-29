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
| `services/recovery/compensate.py` | Explicit scoped undo (create → delete own event; update → restore before-state) |
| `services/verifier/readers.py` | Read paths: mock REST, mock UI HTML (no browser), `CompositeReader` |
| `services/execution/adapters/mock_calendar_api.py` | API route for the mock calendar (create/update/read + compensate) |
| `services/execution/adapters/mock_portal_api.py` | API route for reading a deadline (T0); refuses to guess if ambiguous |
| `services/execution/router.py` | `ExecutionRouter`: authorize → journal → dispatch once → reconcile → maybe switch route |
| `testbed/form_post_adapter.py` | **Simulated** DOM route (HTTP form post, no browser) until Playwright lands |
| `testbed/` | Mock portal + calendar REST/UI, scenarios S1–S8 (see `testbed/README.md`) |

## Router decisions (`RoutedExecution.decision`)

| Decision | Meaning | Suggested step status (advisory for orchestrator) |
|---|---|---|
| `VERIFIED` | read-back found exactly one matching record | VERIFIED |
| `ESCALATED` | outcome unknown; nothing resent, no route switch | UNCERTAIN |
| `ROUTES_EXHAUSTED` | every route tried; read-back proves nothing written | FAILED |
| `NOT_AUTHORIZED` / `IDEMPOTENCY_CONFLICT` / `INVALID_REQUEST` | refused before any write | BLOCKED |
| `READ_OK` / `READ_FAILED` | T0 read result | VERIFIED / FAILED |
| `UNVERIFIED_BASELINE` | B4 research baseline only (`verify_writes=False`) | UNCERTAIN |

Re-running the same request (same idempotency key) after a timeout, restart or escalation
reconciles first and does not resend if the write is already there.

## Scenario results (offline tests, `tests/execution/test_router.py`)

| Scenario | Verifying router | B4 (no verification) |
|---|---|---|
| S1 | VERIFIED, 1 event | – |
| S2 | API proven absent → DOM → VERIFIED, 1 event | – |
| S4 | API "failed" but read-back via UI finds it → VERIFIED, **1 event, DOM never sent** | **2 events (duplicate)** |
| S4, no UI reader | ESCALATED, no resend, 1 event | – |
| S6 | ROUTES_EXHAUSTED, never reported done, 0 events | **false done**, 0 events |
| S7 | VERIFIED, 1 event; rerun dispatches nothing | **2 events (duplicate)** |
| S8 | DOM crash → read-back → VERIFIED, 1 event | – |

These are single deterministic test cases, not the measured B1–B5 evaluation (Stage 5).

## Known limits (Stage 3)

- The DOM route is simulated by HTTP form posts; no browser is involved yet.
- The UI reader parses the mock calendar's own HTML (`data-event-id`); a real UI needs its own reader.
- `CompositeReader` trusts ABSENT from a reader marked `authoritative_for_absence`. That holds for the
  testbed's shared state; a real eventually-consistent calendar may need a delay/second read.
- Update verification compares only the changed fields; an update that hits a timeout and is found
  unapplied is escalated (conservative), not re-sent.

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
