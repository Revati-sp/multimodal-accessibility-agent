# Execution, verifier, recovery and testbed: status and handoff log

Scope: `services/execution/`, `services/verifier/`, `services/recovery/`, `testbed/` and their
tests/docs. Branch `feat/disha-execution`. Newest entry first. Each entry says what is **done**,
what is **mock vs real**, and what **teammates need to do** to plug in.

Everything below runs against the mock testbed or offline fakes. **Nothing here is a live
end-to-end agent**, and nothing has been run against real Google Calendar yet.

Test command: `PYTHONPATH=. pytest -q -rs`. Last run: 147 passed, 1 skipped (opt-in live Google test).

---

## 2026-11-29: Execution service entry point and task events (`3478452`)

**Done**
- `ExecutionService.execute(request)`: one plan step per call. Returns `StepOutcome` with suggested
  `step_status`, `next_action`, `retry_safe`, the read data and the read-back evidence.
- Handles `verify_calendar_event` steps (read-only check of an earlier write by its idempotency key).
- Emits frozen `TaskEvent` v1.0.0: one `step.executed` per route attempt, then one final event.
  `EventSink` interface plus an in-memory sink. A sink failure never changes or repeats a write.
- Same-key calls are serialized in-process (prevents a double send by two concurrent calls).
- Router fix: re-running a write that was compensated (undone) is refused instead of crashing.
- Guide: [execution-service.md](execution-service.md).

**Mock / not done**
- Not wired into the gateway or orchestrator. Journal, approval ledger and sink are in-memory.

## 2026-11-29: Stages 1–6 (`0576a1c` … `1e276d4`)

| Stage | Done | Real or mock |
|---|---|---|
| 1 | Adapter interface, T0–T3 approval gate, write-intent journal, independent verifier | Logic is real; journal/ledger in-memory |
| 2 | Mock student portal + calendar (REST and web UI, shared state), faults S1–S8 | Mock testbed |
| 3 | Mock API adapters, router API→DOM→GUI with reconcile-before-switch, compensation | Against mock testbed |
| 4 | Playwright browser route for the mock calendar and portal, browser reader | Real Chromium, mock pages |
| 5 | B1–B5 × S1–S8 evaluation, 400 trials, results in `testbed/results/` | Mock testbed only ([testbed-results.md](testbed-results.md)) |
| 6 | Google Calendar v3 adapter for a dedicated test calendar | Tested only against an offline fake |

Details: [execution-runbook.md](execution-runbook.md).

---

## What teammates need to do after these changes

### Ramya (orchestrator)
1. **Call the service** for each eligible step: `ExecutionService.execute(ExecutionRequest)`. Decide
   step and task status from `outcome.step_status` / `next_action`; the service never sets `COMPLETED`.
2. **Idempotency keys:** one stable key per logical write, reused on every retry and restart. A
   correction that changes a write's arguments needs a new key (and plan version).
3. **Plan steps:** `verify_calendar_event` must carry `arguments.idempotency_key` of the write it
   checks (the current mock plan in `services/orchestrator/core.py` has empty arguments).
4. **Durable journal:** implement `WriteIntentJournal` (`services/execution/write_journal.py`) on
   PostgreSQL. Only one process may move a key from `INTENDED` to `DISPATCHED` (row lock or
   compare-and-set).
5. **Approval ledger:** implement `ApprovalChecker` (`services/execution/approvals.py`). Grants bind
   user, task, step, plan version, action, `arguments_digest` and expiry; single use per key.
6. **Pass the read data on:** `outcome.execution.evidence['assignment']` from `read_deadline` gives
   the title, due date and time for the create step.

### Yukta (platform)
1. **Event sink:** implement `EventSink.publish(TaskEvent)` on Redis Streams and pass it to
   `ExecutionService`. Dedupe by `event_id`; keep per-task order.
2. **Gateway:** route step execution to the service only through the orchestrator; stream the
   events on `/ws/session`, scoped to the right user and task.
3. **Infra for Ramya's journal and ledger tables** (migrations, connection pool).

### Revati (frontend)
1. **Use only the final event** (`payload.final: true`) to decide what a step shows.
2. Show "done" **only** for a final `step.verified`.
3. `step.uncertain` → "Not confirmed; nothing was resent", with Check Again / Explanation / Stop.
4. Offer Retry only when `payload.retry_safe` is `true`.
5. `approval.requested` → approval dialog for that step and plan version.
6. `task.interrupted` with `next_action: HUMAN_TAKEOVER` → human-takeover screen.
7. Show `payload.route` and `routes_tried` (API / DOM / GUI) in the progress view.

Payload fields and examples: [execution-service.md](execution-service.md).

### All four (contract review; not applied)
1. Add `approval_id` to `ExecutionRequest` (a bool cannot carry a bound approval).
2. No `delete_calendar_event` in the allowlist (compensation stays internal to recovery).
3. Add `step.failed` and `step.blocked` event kinds (today: `step.executed` / `task.updated` with
   `payload.step_status`).
4. Create a shared Google **test** account and calendar named "AccessPilot Test" so the live test
   can run ([google-calendar-setup.md](google-calendar-setup.md)).

## Still open on this side

- Run the live Google Calendar test once the test account exists.
- Harden the evaluation: random (not fixed) faults, an unfamiliar calendar UI.
- Second read for eventually consistent calendars before trusting ABSENT.
- Swap in the durable journal, ledger and Redis sink when they exist, and add integration tests.
- Real GUI-model route (P2); today GUI is a mock with an invented miss rate.
