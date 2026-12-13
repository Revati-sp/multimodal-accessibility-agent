# Execution, verifier, recovery and testbed: status and handoff log

Scope: `services/execution/`, `services/verifier/`, `services/recovery/`, `testbed/` and their
tests/docs. Branch `feat/disha-execution`. Newest entry first. Each entry says what is **done**,
what is **mock vs real**, and what **other layers need to do** to plug in.

The log below is the 2026-11-30 handoff. Since then, the opt-in live Google Calendar tests
have been run (2 passed in 9.47s, 0 events left after cleanup) and the recorded demonstration
wrote one approved event to the AccessPilot Test calendar. See the repository README.
The November log itself describes mock and offline work only.

Test command: `PYTHONPATH=. pytest -q -rs`. Last run (2026-11-30, merged `main` + these changes):
344 passed, 30 skipped without a database; 372 passed, 2 skipped (live Google, live Ollama) with
`ACCESSPILOT_TEST_DATABASE_URL` / `TEST_DATABASE_URL` pointing at a local PostgreSQL.

---

## 2026-11-30: Integration with the merged orchestrator, platform and frontend

**Done**
- **Crash fixed:** when the durable journal refuses a send (another caller holds the key), the
  router no longer raises; it sends nothing, reads back once and returns VERIFIED or ESCALATED.
  Any unexpected error inside execution is returned as ESCALATED with a final event, never raised.
- **Duplicate send across processes fixed:** two processes running the same write at once both
  sent it with the orchestrator's `PostgresWriteJournal` (reproduced on a local database: 2 events). The
  service now holds a per-key lock for the whole step; across processes a PostgreSQL advisory
  lock (`locks.py`). Race test: 1 send, passed 20/20 runs.
- **Wiring:** `factory.build_service_from_env(sink=...)` builds the service from the orchestrator's
  PostgreSQL journal and ledger, the gateway's event sink and the testbed adapters (refuses to start without
  a durable journal unless dev in-memory mode is set).
- **Hand-back for pause/stop/correction:** `orchestrator_reconcile_callback(service)` for the orchestrator's
  `interrupt`. Running writes are only checked (never undone); verified writes made obsolete by a
  correction are undone and the undo confirmed by read-back.
- **Tested together:** the orchestrator's journal (4 scenarios, restart, race, undo), the gateway's
  `RedisStreamSink` on fakeredis (events in order), the orchestrator end to end (pause →
  date correction → obsolete event undone).
- Stage 5 results re-checked: all 400 trial outcomes unchanged.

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
| 6 | Google Calendar v3 adapter for a dedicated test calendar | Offline fake in the default suite. Opt-in live tests later passed; see the README |

Details: [execution-runbook.md](execution-runbook.md).

---

## What other layers need to do (updated 2026-11-30)

### Planning and Orchestration Layer
1. Pass `orchestrator_reconcile_callback(service)` as `reconcile` to `interrupt` (PAUSE, STOP, CORRECT).
2. Done already: calling the service, stable keys, verify-step key, durable journal and ledger.

### Gateway and Platform Layer
1. Build the service once at startup with `build_service_from_env(sink=platform.event_sink)` and
   give it to the orchestrator's dispatch. Nothing calls the service from the gateway yet.
2. Set `ACCESSPILOT_TESTBED_URL` (and `DATABASE_URL`) in Compose; run the testbed as a service.
3. Done already: Redis sink (tested with the service), `/ws/session`, migrations.

### Accessible Client Layer
1. Ignore events with `payload.handback: true` for step status (they are `final: false` notes
   that a write was checked or undone after a pause/correction); optionally show them in history.
2. Everything else unchanged: decide a step only from its final event.

### All layers (Shared Contracts review; not applied)
1. Add `approval_id` to `ExecutionRequest` (a bool cannot carry a bound approval).
2. No `delete_calendar_event` in the allowlist (compensation stays internal to recovery).
3. Add `step.failed` and `step.blocked` event kinds (today: `step.executed` / `task.updated` with
   `payload.step_status`).
4. Put the `/ws/session` protocol and "confirmations returns TaskView" into the contract docs.
5. Create a shared Google **test** account and calendar named "AccessPilot Test" so the live test
   can run ([google-calendar-setup.md](google-calendar-setup.md)).

## Still open on this side

- Harden the evaluation: random (not fixed) faults, an unfamiliar calendar UI.
- Second read for eventually consistent calendars before trusting ABSENT.
- Run the PostgreSQL tests in CI (they need a database service; today they run locally only).
- Real GUI-model route (P2); today GUI is a mock with an invented miss rate.
