# Frontend integration handoff

For Yukta, Ramya and Disha. Contract version: **schema 1.0.0** (frozen). Branch: `feat/revati-accessibility`.

## Endpoints consumed

All are called through `src/transport/httpTransport.ts`. Responses are validated in `src/api/contracts.ts`; a response that breaks the contract is shown as “Unexpected response” and is not rendered.

| Method | Path | Body sent | Used for |
|---|---|---|---|
| GET | `/health/ready` | — | Mode banner (shows the `mode` and `storage` the backend reports) |
| POST | `/api/v1/tasks` | `{"instruction","timezone","mode":"mock"}` | New Task (always `mode:"mock"`, because `live` returns 501) |
| GET | `/api/v1/tasks/{id}` | — | Authoritative state; polled every 3 s while no stream exists |
| GET | `/api/v1/tasks/{id}/journal` | — | History page |
| GET | `/api/v1/tasks/{id}/summary` | — | “What happened?” |
| POST | `/api/v1/tasks/{id}/interrupt` | `{"kind":"PAUSE"\|"RESUME"\|"STOP"}` or `{"kind":"CORRECT","instruction":"…"}` | Controls |
| POST | `/api/v1/tasks/{id}/confirmations/{step_id}` | `{"approved":true\|false,"plan_version":N,"confirmation_text":null}` | Approval dialog |
| WS | `/ws/session` | `{"type":"auth","token":…}` then `{"type":"subscribe","task_id":…,"after_event_id"?}` | Only when `VITE_ENABLE_WEBSOCKET=true` (protocol from `feat/yukta-platform`) |
| POST | `/dev/token` | `{"user_id":…}` | Dev only, when `VITE_DEV_AUTH_USER` is set; same token used on HTTP (`Authorization: Bearer`) and the socket |

**Error handling:**

| Response | How the frontend shows it |
|---|---|
| 404 | “Not found” |
| 409 `stale plan version` | “The plan changed”; the task is reloaded and the old approval is disabled |
| Other 409 | “Not allowed right now” |
| 422 | The validation messages |
| 501 | “Not available yet … no action was taken” |
| Network failure | “Cannot reach AccessPilot” |
| Timeout | “May or may not have taken effect”; for create: “check history before submitting again” |

**Verified in this session against the real mock gateway**, through the Vite proxy:

- `curl`: create 201, pause 200, approval 501, stale approval 409, summary 200
- Headless browser: create, polling label, pause confirmed, correction to plan v2

## `/ws/session` (Yukta's protocol on `feat/yukta-platform`)

Implemented in `openTaskSocket` (`src/transport/httpTransport.ts`):

- After the socket opens, the client sends `auth` (the token, or `null`) and then `subscribe` for the one task on screen. On reconnect it adds the `after_event_id` of the last event it saw. Events are still deduplicated by `event_id`.
- Every (re)connect triggers `GET /api/v1/tasks/{id}`, as the gateway recommends.
- Close codes 4401 (auth), 4404 (unknown task or not yours), 4400 (bad message) and 4429 (too many subscriptions) stop the stream without reconnecting. 4503 (no Redis) does the same. In every one of these cases the client falls back to polling and says why on screen.
- Any other close reconnects with capped exponential backoff, and gives up after 6 attempts, after which it polls.

**Live check on 2026-11-29** against Yukta's real gateway and `ws.py`. Redis was fakeredis, and a local test-only route published TaskEvents in place of the execution service. The harness was not committed.

| Check | Result |
|---|---|
| Client frames | `auth` (dev token for `alice`), then `subscribe` |
| Live `step.ready` and `step.executed` | Rendered as “Action sent … Not done yet”, route DOM, announced in the polite live region |
| Reload | History replayed on subscribe (2 frames) and rendered |
| Task owned by `bob` | HTTP 404, then socket closed with 4404. Page shows “Not found”; nothing leaked |
| Gateway without Redis | Socket closed with 4503. Page shows “The live update stream is unavailable … Checking the backend every 3 seconds instead”. Pause still worked |

**Found for Yukta:** neither `requirements*.txt` nor the Dockerfile installs a WebSocket library for uvicorn. A real gateway process therefore answers `/ws/session` with 404 (“No supported WebSocket library detected”). TestClient-based tests don't catch this. Adding `websockets` (or `uvicorn[standard]`) fixes it; I installed it locally only, to run the check above.

## Events consumed

`useTaskEvents` validates each event and works as follows:

- An unsupported `schema_version` is shown as a visible error and counted as rejected.
- Events for another `task_id` are ignored.
- Events are deduplicated by `event_id`.
- Every accepted event triggers `GET /tasks/{id}`. The TaskView stays the source of truth, and events are notifications.

| kind | What the UI does |
|---|---|
| `task.created` | Announce “Task created.” |
| `task.updated` | Refresh. Announce only ESCALATED, FAILED or CANCELLED |
| `step.ready` | Announce “Starting: …” |
| `step.executed` | Show “Action sent: adapter reported SUCCESS. Not done yet” with the route. Never “done” |
| `step.verified` | Show “Verified” and the evidence |
| `step.uncertain` | Show the Unknown Outcome panel: “The action may have occurred, but it has not been confirmed.” Options are Check again, What happened? and Stop. No Retry |
| `approval.requested` | Show “Approval needed” and Review action, bound to `step_id` and the current `plan_version` |
| `task.interrupted` | Announce pause, resume, stop or correction |
| `task.completed` | “Completed and verified”, only because the backend says COMPLETED |

## Human takeover (T3) data required

The takeover screen appears when the current not-yet-verified step has `risk_tier: "T3"` and the task is PAUSED, AWAITING_APPROVAL or ESCALATED. It uses frozen fields only.

- **Resume:** “I have finished signing in” sends `{"kind":"RESUME"}`. The backend decides whether to continue.
- **Proposed (A7):** a `reason: "human_takeover_required"` payload key on the pause event, so the screen can be announced explicitly.
- **Optional:** an http(s) `url` in the step arguments is offered as a link.

## Voice and typed commands

`src/speech/voiceCommands.ts` is a TypeScript port of Ramya's `intent.py` phrase rules, and is checked against the Python classifier on 24 phrases.

- **Act immediately:** PAUSE, RESUME and STOP send the interrupt. STATUS calls the summary.
- **Open review only, never act blind:** APPROVE and REJECT open the approval review; CORRECT opens the correction form pre-filled.
- **Ramya:** if you change the phrase table, please tell me so both stay in step.

## Approval data required

The frontend needs:

- From the TaskView step: `task_id`, `step_id`, `plan_version`, `action`, `application`, `arguments` (exact values to display), `risk_tier`.
- From the `approval.requested` payload or a journal entry for the **current** plan version: `step_id`.
- Optionally `expires_at`.

If the backend reports `AWAITING_APPROVAL` without saying which step, the UI says so and offers no approval. It never guesses.

## Uncertainty data required

- Step `status: UNCERTAIN`, and the task status (RECOVERING or ESCALATED).
- `reason` (for example `timeout_after_save`), `route`, and `verification: UNKNOWN` when read-back cannot decide.
- `GET /summary` must explain in plain language what is and is not known.

## Current mock fixtures

- `src/fixtures/mockTasks.ts`: a TaskView for every status (created, planning, ready, executing, verifying, verified step, awaiting approval, paused, corrected v2, completed, failed, cancelled, unknown outcome, recovering). It also holds the exact gateway create response and the documented HTTP error bodies (404, 409 stale/illegal, 422, 501).
- `src/fixtures/mockEvents.ts`: the documented `step.uncertain` example, a duplicate event, an event for another task, an unsupported schema version, and an unknown kind.
- `src/transport/mockTransport.ts`: deterministic scenarios (standard, timeout-after-save, stale-approval, network-error).

## Backend capabilities still missing

| Missing | Owner | Frontend impact today |
|---|---|---|
| Step execution and verification behind the gateway | Ramya / Disha | Progress only advances in demo mode |
| Approval ledger on `main` (recording implemented on `feat/yukta-platform`) | Yukta / Ramya | Shows 501 honestly on `main`; on Yukta's branch it re-reads the task after a decision |
| `/ws/session` on `main` (implemented on `feat/yukta-platform`; WebSocket library missing from requirements) | Yukta | Uses it when enabled; polling fallback |
| Typed event payloads (A1) and journal timestamps (A3) | All | Route and evidence show as “Not reported yet”; times as “Time not recorded” |
| CORS or same-origin hosting | Yukta | Development only, via the Vite proxy |
| ASR service | Ramya | Browser Web Speech API or simulated transcript, behind `SpeechInputAdapter` |
| Keep UNCERTAIN on correction | Ramya | See the safety note in `contract-amendment-proposal.md` |

Proposed contract changes (not applied): [`contract-amendment-proposal.md`](contract-amendment-proposal.md).
