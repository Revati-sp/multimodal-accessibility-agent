# Event contract — Redis Streams and `/ws/session` (amendment A1, pending review by every layer)

Typed schema: `TaskEvent` (`shared/schemas.py`). Mandatory fields: `schema_version`, `event_id`, `task_id`, `plan_version`, `kind`, `created_at`, `payload`.

Allowed `kind`: `task.created`, `task.updated`, `step.ready`, `step.executed`, `step.uncertain`, `step.verified`, `task.interrupted`, `task.completed`, `approval.requested`.

Consumer rules: per-event deduplication by `event_id`; reject unsupported schema versions; write journal and state transactionally before acknowledging; preserve ordering per task or use optimistic `plan_version` checks; no raw secrets or private page content in events.

## Transport on `main` (A1)

| Stream | Written by | Read by |
|---|---|---|
| `ap:events` | `RedisStreamSink.publish` (the `EventSink` given to the execution service) | consumer groups |
| `ap:task:<task_id>` | same MULTI/EXEC as `ap:events` | `/ws/session` replay + live |
| `ap:events:dead` | consumers: invalid or unsupported-version events | humans |

Publishing is at-least-once (a failed publish is queued and re-sent in order), so **every consumer must dedupe by `event_id`**. Consumers acknowledge only after successful processing.

Payload conventions from the execution service (Execution and Verification Layer, see `docs/execution-service.md`), listed here because the UI depends on them: only the event with `payload.final: true` decides a step's status; attempt events (`final: false`) and events with `handback: true` are progress/history notes only; `retry_safe: true` is the only signal that a retry may be offered.

## `/ws/session` protocol (A1)

Client → server, JSON text frames, each ≤ 4 KiB:

1. `{"type":"auth","token":"<token or null>"}` — must be the **first** message, within 5 s. `null` is accepted only in `AUTH_MODE=optional`.
2. `{"type":"subscribe","task_id":"...","after_event_id":"<optional>"}` — allowed only for the token user's own tasks. The server first **replays** that task's recent events (all, or only those after `after_event_id`; if that id is unknown or trimmed, all), then streams new ones live.
3. `{"type":"unsubscribe","task_id":"..."}` — optional.

Server → client: **only** `TaskEvent` v1.0.0 JSON objects, one per frame. **No acks or other message types.** Events are re-validated before sending; events of tasks the connection did not subscribe to are never sent; duplicates on one connection are dropped (clients must still dedupe by `event_id`, because replay after reconnect repeats events).

Errors close the socket with these codes. **All five mean "do not reconnect automatically"**; any other close or network drop may reconnect with backoff.

| Code | Meaning | Client action |
|---|---|---|
| 4400 | malformed, oversized or unknown message | fix the client; stop |
| 4401 | auth missing, invalid, expired or not first within 5 s | obtain a new token; stop |
| 4404 | unknown task or not the user's (same answer) | stop subscribing to that task |
| 4429 | more than 20 subscriptions on one connection | unsubscribe some; stop |
| 4503 | event stream unavailable (no Redis / Redis down) | fall back to polling `GET /api/v1/tasks/{id}` |

On reconnect: send `auth` again, `subscribe` again (with `after_event_id` = last event seen), and re-read the task over HTTP to refresh its state.

Known limits: the token is checked at connect only (an open socket outlives token expiry); each connection holds one Redis connection while waiting.

Example:

```json
{"schema_version":"1.0.0","event_id":"7a3d8f59-d2e8-4a23-8e78-e4fa0fe454e0","task_id":"task-1","plan_version":1,"kind":"step.uncertain","created_at":"2026-11-14T12:00:00Z","payload":{"step_id":"create-event","route":"API","reason":"timeout_after_save"}}
```

A `step.uncertain` must trigger reconciliation; it cannot be treated as permission to resubmit.
