# Execution service: how to call it and what it emits

**Status:** implemented and tested offline against the mock testbed (`tests/execution/test_service.py`).
In-memory journal, approval ledger and event sink only; not wired into the gateway or orchestrator
yet, and not a live end-to-end agent.

Code: `services/execution/service.py` (entry point), `services/execution/events.py` (events).

## For the orchestrator (Ramya): calling it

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

### What the durable journal must guarantee (for Ramya's PostgreSQL version)

`WriteIntentJournal` (`services/execution/write_journal.py`). In one process the service serializes
calls with the same key. Across processes the journal must make the first dispatch of a key
atomic: only one caller may move a key from `INTENDED` to `DISPATCHED` (compare-and-set / row lock).

## For the event stream (Yukta) and the UI (Revati)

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

- Not wired into the gateway (`/ws/session`) or orchestrator; no Redis publisher yet (Yukta).
- Events from one call are published in order, but the service does not order events across tasks.
- Journal, approval ledger and sink are in-memory; cross-process key claiming needs the durable journal.
- Proposed contract additions (need all-four review, not applied): a `step.failed` / `step.blocked`
  event kind, so failures and refusals need not use `step.executed` / `task.updated`; and
  `approval_id` on `ExecutionRequest` (see the runbook).
