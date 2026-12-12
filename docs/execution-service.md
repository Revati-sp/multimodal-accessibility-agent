# Execution service: how to call it and what it emits

**Status:** implemented and tested against the mock testbed, with the Planning and Orchestration Layer's PostgreSQL journal on a
local test database and the Gateway and Platform Layer's Redis sink on fakeredis (`tests/execution/test_service.py`,
`test_integration.py`, `test_postgres_journal.py`). The gateway does not call it yet. Not a live
end-to-end agent.

Code: `services/execution/service.py` (entry point), `events.py` (events), `factory.py` (wiring),
`locks.py` (per-key locking).

## Building the service (wiring)

```python
from services.execution.factory import build_service_from_env
service = build_service_from_env(sink=platform.event_sink)   # the gateway's RedisStreamSink
```

| Variable | Meaning |
|---|---|
| `ACCESSPILOT_TESTBED_URL` | mock portal + calendar base URL (required) |
| `DATABASE_URL` | PostgreSQL: the orchestrator's `PostgresWriteJournal` + `PostgresApprovalLedger`, and a cross-process key lock |
| `ACCESSPILOT_ALLOW_IN_MEMORY=1` | dev only: in-memory journal/ledger when `DATABASE_URL` is unset (otherwise it refuses to start) |
| `ACCESSPILOT_ALLOW_T1_WRITES` | `1` (default) auto-allows reversible T1 test writes; `0` requires a grant |
| `ACCESSPILOT_LIVE_GOOGLE=1` | also route `google_calendar` steps to the Google **test** calendar |

Or build it from parts: `build_mock_service(base_url, journal=..., approvals=..., sink=..., key_lock=...)`.
Routes are API → DOM → GUI (GUI is the mock adapter; `include_mock_gui=False` leaves it out).

## For the orchestrator (Planning and Orchestration Layer): calling it

```python
from services.execution.service import ExecutionService
from services.execution.events import InMemoryEventSink

service = ExecutionService({'student_portal': router, 'mock_calendar': router}, sink)
outcome = service.execute(execution_request)   # ExecutionRequest or an equivalent dict
```

- One call runs **one plan step**. It validates the request against `shared/schemas.py`
  (raises `pydantic.ValidationError` if invalid → gateway returns 422).
- The service **never** sets a task `COMPLETED`. Use `outcome.step_status` and `outcome.next_action`
  to decide; the task state is yours.
- **Same idempotency key = same logical write, always.** Re-running a step with the same key after a
  timeout, crash or restart is safe: it reconciles first and does not resend if the write exists.
  A new logical write (e.g. after a correction changed the arguments) needs a **new** key.
- Data a step read (e.g. the deadline) is in `outcome.execution.evidence`
  (`['assignment']` for `read_deadline`), **not** in events.

### `StepOutcome` fields

| Field | Meaning |
|---|---|
| `decision` | what happened (table below) |
| `step_status` | suggested `StepStatus` for the step |
| `next_action` | what to do next (table below) |
| `retry_safe` | `True` only if re-running with the same key may send again and is proven not to duplicate |
| `risk_tier` | effective tier (max of declared and the action's minimum) |
| `detail` | short explanation (our own text; no external content) |
| `execution` / `verification` | last adapter result / the independent read-back that decided it |
| `routed` | full router record (attempts, routes); `None` for verify steps |
| `events`, `publish_failures` | every event emitted, and how many the sink refused |

### Decisions

| `decision` | `step_status` | `next_action` | `retry_safe` | final event `kind` |
|---|---|---|---|---|
| `VERIFIED` | VERIFIED | CONTINUE | no | `step.verified` |
| `READ_OK` | VERIFIED | CONTINUE | no | `step.verified` |
| `ESCALATED` | UNCERTAIN | ESCALATE_TO_HUMAN | **no** | `step.uncertain` |
| `ROUTES_EXHAUSTED` | FAILED | RETRY_OR_REPLAN | yes | `step.executed` |
| `READ_FAILED` | FAILED | RETRY_OR_REPLAN | yes | `step.executed` |
| `ABSENT` (verify step) | FAILED | RETRY_OR_REPLAN (REPLAN if the write was undone) | yes (no if undone) | `step.executed` |
| `NOT_AUTHORIZED` T1/T2 | BLOCKED | REQUEST_APPROVAL | no | `approval.requested` |
| `NOT_AUTHORIZED` T3 | BLOCKED | HUMAN_TAKEOVER | no | `task.interrupted` |
| `IDEMPOTENCY_CONFLICT` | BLOCKED | FIX_REQUEST | no | `task.updated` |
| `INVALID_REQUEST` | BLOCKED | FIX_REQUEST | no | `task.updated` |
| `UNVERIFIED_BASELINE` | UNCERTAIN | ESCALATE_TO_HUMAN | no | `step.uncertain` (B4 research baseline only) |

`ESCALATED` means the outcome could not be confirmed (source down, duplicate, field mismatch). Do
**not** resend; tell the user. After the cause is fixed, a `verify_calendar_event` step or a re-run
with the same key reconciles again.

### `verify_calendar_event` steps

```json
{"id": "verify-event", "action": "verify_calendar_event", "application": "mock_calendar",
 "risk_tier": "T0", "arguments": {"idempotency_key": "<key of the create/update step>"}}
```

`arguments.idempotency_key` is required. Expected fields come from that write's journal entry. If
the journal has no entry (e.g. the in-memory journal after a restart), pass `title`, `date` and
optionally `start_time` (and `event_id`) in the verify step's arguments. The verify step only reads;
the only journal change it makes is promoting an unconfirmed write to `VERIFIED`.

### Approvals (T2, or T1 when policy does not auto-allow)

The `approval.requested` event carries `arguments_digest`. Your approval ledger must implement
`ApprovalChecker` (`services/execution/approvals.py`): a grant bound to user, task, step,
plan_version, action, that digest and an expiry, usable for one idempotency key. Then re-run the step.

### Pause, stop and correction: the `reconcile` callback

```python
from services.execution.service import orchestrator_reconcile_callback
store.interrupt(task_id, kind, instruction, reconcile=orchestrator_reconcile_callback(service))
```

The callback gets `(task_id, step, plan_version)` with the step as it was dispatched and returns a
`ReconcileReport` (`result`, `detail`, read-back evidence, undo before/after):

- **RUNNING write** (pause, stop, correction): **check only**, never undo. A pause must not delete
  an event the user still wants. `VERIFIED` = it landed; `ABSENT` = never written, same key is safe;
  `UNKNOWN` = escalate; `NOTHING_SENT` = never journaled.
- **VERIFIED write made obsolete by a correction**: scoped undo (delete our own event / restore the
  before-state), confirmed by read-back → `COMPENSATED`. Never undone if the write cannot be
  confirmed (`NOT_UNDONE`), if the step is T2+ (needs approval), or if the undo outcome is unknown
  (`UNDO_UNKNOWN`: escalate). Calling it twice gives `ALREADY_COMPENSATED`.
- Each call also publishes a `task.updated` event with `payload.handback: true`, `final: false`.
- The callback waits for an in-flight send of the same key to finish before checking.

### Several processes

Calls with the same idempotency key are serialized for the **whole step**. With `DATABASE_URL` the
factory uses a PostgreSQL advisory lock per key (`locks.py`), so two gateway/worker processes
cannot both send. The journal's INTENDED → DISPATCHED compare-and-set alone is not enough: a
second caller with an older snapshot could send again after the first has moved past DISPATCHED
(shown by `test_two_processes_racing_for_one_key_send_once`). If a journal still refuses a send,
the service sends nothing, reads back once, and returns `VERIFIED` or `ESCALATED`. Any unexpected
error inside execution (e.g. the database drops mid-step) is returned as `ESCALATED`, never raised.

## For the event stream (Gateway and Platform Layer) and the UI (Accessible Client Layer)

Events are frozen `TaskEvent` v1.0.0 objects. Implement `EventSink.publish(event)` (e.g. Redis
Streams). Per step execution, in order:

1. zero or more **attempt** events (`kind: step.executed`, `payload.final: false`), one per route tried;
2. exactly one **final** event (`payload.final: true`), always last.

Only the final event decides step status. If `publish` raises, execution is unaffected and the
events are still in `outcome.events` for re-publishing; consumers dedupe by `event_id`.

Attempt payload:

```json
{"final": false, "step_id": "create-event", "idempotency_key": "…", "attempt": 1,
 "route": "API", "adapter": "mock_calendar_api", "outcome": "FAILED",
 "verification": "ABSENT", "reconcile": "RETRY_OR_REPLAN", "error_category": "UNAVAILABLE"}
```

Final payload:

```json
{"final": true, "step_id": "create-event", "action": "create_calendar_event",
 "application": "mock_calendar", "idempotency_key": "…", "risk_tier": "T1",
 "decision": "VERIFIED", "step_status": "VERIFIED", "next_action": "CONTINUE", "retry_safe": false,
 "route": "DOM", "routes_tried": ["API", "DOM"], "dispatch_count": 2,
 "verification": "VERIFIED", "reason": "record_matches", "external_id": "evt-0001",
 "detail": "independent read-back matches the write"}
```

`approval.requested` adds `arguments_digest`. Payloads hold ids, codes and counts only: no event
titles, page text, arguments, external error messages or credentials.

Suggested UI wording: show "done" **only** for a final `step.verified`. `step.uncertain` →
"Couldn't confirm; nothing was resent". `retry_safe: true` → a retry button is safe to offer.

## Not done / known gaps

- The gateway does not build the service or call dispatch with it yet (Gateway and Platform Layer / Planning and Orchestration Layer).
- Live Google route is wired but never run against real Google (no shared test account yet).
- Events from one call are published in order, but the service does not order events across tasks.
- Proposed contract additions (need review by every layer, not applied): a `step.failed` / `step.blocked`
  event kind, so failures and refusals need not use `step.executed` / `task.updated`; and
  `approval_id` on `ExecutionRequest` (see the runbook).
