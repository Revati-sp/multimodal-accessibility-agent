# HTTP API and service contracts — frozen v1 (amendment A1, pending review by every layer)

All paths are relative to the gateway; all payloads are JSON and validated with `shared/schemas.py`. HTTP responses use standard errors with `{ "detail": "..." }`. Internal service communications may use HTTP or typed in-process adapters as long as they preserve these schemas. Tasks still run against the MOCK testbed / mock plans only; no live calendar write is wired.

**Amendment A1** (this PR) records behaviour now on `main` that the frontend relies on. It does **not** change `shared/schemas.py` or `SCHEMA_VERSION` (still `1.0.0`). Changed rows are marked **A1**.

**Amendment A2** adds `POST /api/v1/speech/transcribe`. It does not change `shared/schemas.py` or `SCHEMA_VERSION`. The body is audio, not a task schema. The route does not create a task, call the planner, dispatch a step, or access Google Calendar.

## Authentication and ownership (A1)

- HTTP: `Authorization: Bearer <token>`. The gateway decides the user from the token only; any `user_id` in a request body is ignored.
- Development tokens: `POST /dev/token {"user_id":"alice"}` → `{access_token, token_type, expires_in}`, only when `APP_ENV=dev` (otherwise 404). Not a production identity system.
- `AUTH_MODE=optional` (current default): no token = shared user `dev-anonymous`; an **invalid** token is always 401. `AUTH_MODE=required`: no token = 401. Switching to `required` needs a real sign-in flow in the frontend first.
- A task is visible only to the user who created it. Another user's task, or an unknown task, returns **404** (never 403), so existence is not revealed.
- The **same token** must be used for HTTP and `/ws/session`, otherwise a subscribe is rejected (4404).

## Public endpoints

| Method | Path | Request | Response | Behavior on `main` |
|---|---|---|---|---|
| POST | `/api/v1/tasks` | `TaskCreate` | `TaskView`, 201 | plan created by the orchestrator; owner = token user; **no execution** |
| GET | `/api/v1/tasks/{task_id}` | none | `TaskView` | durable (PostgreSQL) when the gateway has `DATABASE_URL`, else in-memory |
| GET | `/api/v1/tasks/{task_id}/journal` | none | `{task_id,journal}` | from the task record |
| GET | `/api/v1/tasks/{task_id}/summary` | none | `{task_id,status,plan_version,summary}` | text built only from the record; never claims done without a verified step |
| POST | `/api/v1/tasks/{task_id}/interrupt` | `InterruptRequest` | `TaskView` | pause/resume/correct/stop/status; 409 on illegal transition |
| POST | `/api/v1/tasks/{task_id}/confirmations/{step_id}` | `ApprovalRequest` | **`TaskView`, 200 (A1)** | records an approval/rejection bound to token user, task, step, plan version and an expiry (`APPROVAL_TTL_S`, default 600 s — to confirm). **Does not execute the step.** 409 stale plan version or illegal state; 404 unknown/not-owned task or unknown step. Rejection pauses the task. |
| GET | `/health/live` | none | `{status}` | process up |
| GET | `/health/ready` | none | `{status,mode,storage,model,components}` **(A1: `components` added)** | 200 when every configured dependency is ok, else 503 `status: degraded`. `storage`: `postgres` or `in-memory`. `components`: `database`, `redis`, `model`, `event_outbox` as configured (an `execution` component follows with the dispatch-wiring PR) |
| POST | `/dev/token` **(A1)** | `{user_id}` | `{access_token,token_type,expires_in}` | dev only (`APP_ENV=dev`), else 404 |
| POST | `/api/v1/speech/transcribe` **(A2)** | audio body, not JSON | `{transcript,model,audio_ms,latency_ms}` | see below |
| WS | `/ws/session` **(A1)** | client messages below | `TaskEvent` frames only | **implemented**; protocol in `docs/event-contracts.md` |

Example request:

```json
{"instruction":"Add a reminder for my next assignment","timezone":"America/Los_Angeles","mode":"mock"}
```

Example controls:

```json
{"kind":"PAUSE"}
{"kind":"CORRECT","instruction":"Actually change it to Thursday at 4 pm"}
```

**Responses:** `401` missing (when required) or invalid token; `404` unknown or not-owned task, unknown step; `409` illegal state transition/stale plan; `422` invalid schema; `501` unsupported live capability (`mode: live`). Do not return HTTP 200 for simulated successful external work. Every response carries `X-Request-ID` (the caller's if it is 8–64 safe characters, otherwise generated).

### Speech transcription (A2)

`POST /api/v1/speech/transcribe` accepts one recording and returns text. Authentication matches the other HTTP routes. The audio is not stored, not logged, and not written into a task.

| | |
|---|---|
| `Content-Type` | `audio/wav`, `audio/x-wav`, or `audio/wave` for a WAV file; `application/octet-stream` or `audio/pcm` for raw PCM |
| WAV / PCM layout | 16 kHz, mono, signed 16-bit little-endian. Other rates, channel counts, and encodings are rejected |
| Length | at least 0.1 seconds and at most 60 seconds |
| 200 | `{"transcript":"...","model":"faster-whisper-small","audio_ms":100.0,"latency_ms":1.2}` |
| 422 | invalid, too short, or too long. `detail` is a short reason |
| 503 | the local recognizer is not installed, could not load, or failed. No task was created |

The recognizer is faster-whisper `small` on the whole clip, with its own VAD filter (the same setting as research system M1-F). The research M1 and M1-F classes are not this endpoint. `transcript` may be empty when the clip has no words. The client must show the text for editing. This route never calls `POST /api/v1/tasks`.

## Internal typed operations

`planner.generate(instruction, context) -> Plan` (Planning and Orchestration Layer); `executor.execute(ExecutionRequest) -> ExecutionResult` (Execution and Verification Layer); `verifier.verify(ExecutionResult, expected_state) -> VerificationResult` (Execution and Verification Layer); `orchestrator.apply_event(TaskEvent) -> TaskView` (Planning and Orchestration Layer); `model_router.infer(role,prompt,json_schema,privacy) -> parsed_result` (Gateway and Platform Layer; implemented, privacy defaults to `private` = local only, fail closed).

## Data contract hard rules

`Plan.steps` must have unique IDs and form an acyclic dependency graph. A `TaskStep` action must be in the allowlist. `ExecutionResult.outcome=SUCCESS` means the adapter reported success, **not** externally verified completion. `VerificationResult.status=VERIFIED` requires evidence; `UNKNOWN` blocks blind retry. Idempotency keys are stable for a single logical write, including retries. Plan correction increments `plan_version` and old approvals are invalid.

## Open items — NOT decided by this amendment

To agree in the Shared Contracts review (all layers):

1. **Dispatch trigger.** Nothing calls `dispatch()` yet, so steps never run and tasks never reach `AWAITING_APPROVAL` on their own. Options: gateway background dispatch after create / RESUME / approval (behind `AUTO_DISPATCH=1`, no API change); a separate worker; or a new `POST /tasks/{id}/dispatch` endpoint (API change).
2. `approval_id` on `ExecutionRequest` (schema change → `SCHEMA_VERSION` bump).
3. `step.failed` / `step.blocked` event kinds (schema change → bump, all consumers in one PR).
4. A delete action vs. keeping undo internal to recovery.
5. Approval expiry: is `APPROVAL_TTL_S` = 600 s right, and should `TaskView` expose it?
6. Shared Google **test** account and calendar for the live adapter test.

## Schema evolution

Update `SCHEMA_VERSION` plus example payloads, tests, and every consumer in the same reviewed PR. No autonomous coding agent may change a contract alone.
