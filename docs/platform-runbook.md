# Platform runbook: gateway, events, database, model router, Compose

Component: Gateway and Platform Layer (`services/gateway/`, `services/model_router/`, `infra/`). Branch `feat/yukta-platform`.

**Status (2026-11-29):** implemented and tested locally. Tasks themselves still live in the
in-memory mock store (`services/orchestrator/core.py`) until the durable orchestrator is wired in,
so `/health/ready` honestly reports `storage: in-memory`. Nothing here is a live end-to-end agent.

## 1. Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate      # once per new terminal: source .venv/bin/activate
pip install -r requirements.txt -r requirements-platform.txt
PYTHONPATH=. pytest -q -rs                               # unit + contract tests, no services needed

docker compose -f infra/compose.yaml up --build -d       # mock mode: postgres, redis, migrate, gateway
docker compose -f infra/compose.yaml ps -a               # migrate: Exited (0); gateway: (healthy)
curl -s http://127.0.0.1:8000/health/ready
docker compose -f infra/compose.yaml down                # stop (data kept in volumes)
```

Live local model (Ollama running on the host, model pulled):

```bash
docker compose -f infra/compose.yaml -f infra/compose.live.yaml up --build -d
curl -s http://127.0.0.1:8000/health/ready              # "model":"live", provider ollama status ok
```

Optional integration tests:

```bash
TEST_DATABASE_URL=postgresql://accesspilot:<password>@127.0.0.1:55432/accesspilot PYTHONPATH=. pytest tests/platform -q -rs
OLLAMA_LIVE_MODEL=gemma4:e4b PYTHONPATH=. pytest tests/platform/test_model_router_live.py -q -rs -s
```

Without these variables the tests are **skipped with a recorded reason**, never silently passed.

## 2. What runs where

| Compose service | Purpose | Port (host) |
|---|---|---|
| `postgres` | PostgreSQL 16 | `127.0.0.1:55432` |
| `redis` | Redis 7 (append-only) | `127.0.0.1:56379` |
| `migrate` | `alembic upgrade head`, then exits 0 | none |
| `testbed` | MOCK student portal + calendar (seeded faults); watch it at `/calendar` | `127.0.0.1:8800` |
| `gateway` | FastAPI on uvicorn; starts only after `migrate` succeeded and `testbed` is up | `127.0.0.1:8000` |

All ports are loopback-only (a test enforces this). Settings: see `.env.example`; copy it to
`infra/.env` for Compose. `.env` files are git-ignored.

## 3. Health

`GET /health/live` → `{"status":"ok"}` (process is up).

`GET /health/ready` → 200 when every **configured** dependency is ok, 503 (`status: degraded`)
otherwise. Not configured is fine (mock mode). Example (mock mode in Docker):

```json
{"status":"ok","mode":"mock","storage":"in-memory","model":"mock",
 "components":{"database":{"status":"ok","pool_size":1,"pool_available":1},"redis":{"status":"ok"},
  "model":{"status":"ok","mode":"mock","providers":[{"status":"ok","provider":"mock","model":"deterministic-mock"}]},
  "event_outbox":{"status":"ok","queued":0}}}
```

The documented fields (`status, mode, storage, model`) are unchanged; `components` is an
addition flagged for contract review. In live mode, `components.model` checks that Ollama is
reachable **and** the model is installed. Hosted providers are only checked for configuration
(probing them would spend quota on every health check).

### Execution service (built at startup; dispatched only with `AUTO_DISPATCH=1`)

When `ACCESSPILOT_TESTBED_URL` is set (Compose sets `http://testbed:8800`), the gateway builds the
`ExecutionService` **once** at startup with `build_service_from_env(sink=platform.event_sink)`: the Planning and Orchestration Layer's
durable write journal + approval ledger (needs `DATABASE_URL`; otherwise startup fails, unless
`ACCESSPILOT_ALLOW_IN_MEMORY=1` for dev) and the Redis sink. `/health/ready` gains
`components.execution` (testbed reachable by TCP only; an HTTP probe would disturb its fault scenarios).

**Auto-dispatch (MOCK testbed only, opt-in).** With `AUTO_DISPATCH=1` *and* an execution service, the
gateway queues one background `store.dispatch(task_id, service=..., user_id=<owner>)` after a successful
create, approval (not rejection), `RESUME` and `CORRECT` (`services/gateway/dispatch.py`). Default `0`:
nothing is dispatched, exactly as before. Without `ACCESSPILOT_TESTBED_URL` the flag does nothing (warning
logged). The HTTP response is the task as accepted, before that dispatch; poll `GET /api/v1/tasks/{id}` or
use `/ws/session` for progress.

All rules stay in the orchestrator and execution service: dependencies, plan version, approval bound to
user/step/version/arguments/expiry, pause/stop, risk tiers (T1 auto-allow follows the execution policy,
`ACCESSPILOT_ALLOW_T1_WRITES`; when off, T1 asks for approval like T2), the write journal's idempotency key, and COMPLETED only after the
`verify_calendar_event` step is independently verified. A correction leaves the task `PAUSED`
(orchestrator rule): `RESUME` runs the corrected plan, without re-running steps it left verified.
Dispatches of one task are serialized in the process. In in-memory dev mode the gateway copies a recorded
approval into the execution service's in-memory grant ledger (Postgres does this via `record_grant`).
`components.execution.auto_dispatch` in `/health/ready` shows the flag.

**Assignment selection.** The (mock, deterministic) planner copies one course code named in the
instruction (`CS 601`, `cs601`, `HCI-520`) into `read_deadline.arguments.course`. The portal read must then
match exactly one assignment, otherwise the read FAILS and nothing is written; two different course codes
are refused at planning (HTTP 422). Nothing is guessed. Titles are not extracted yet.

**Approval step.** With `ACCESSPILOT_ALLOW_T1_WRITES=0` the calendar write (T1) waits in
`AWAITING_APPROVAL` for a bound approval; with `1` (default) it runs without one.

Demo (MOCK only; testbed seed 1 has exactly one CS 601 assignment):

```bash
uvicorn testbed.app:create_app --factory --host 127.0.0.1 --port 8100
APP_ENV=dev AUTO_DISPATCH=1 ACCESSPILOT_ALLOW_IN_MEMORY=1 ACCESSPILOT_ALLOW_T1_WRITES=0 \
  ACCESSPILOT_TESTBED_URL=http://127.0.0.1:8100 uvicorn services.gateway.main:app --port 8000
curl -X POST 127.0.0.1:8100/__testbed/reset -H 'Content-Type: application/json' -d '{"seed":1}'
# then: POST /api/v1/tasks {"instruction":"Read my CS 601 assignment deadline and add it to my calendar."}
#       -> AWAITING_APPROVAL; POST .../confirmations/create-event {"approved":true,"plan_version":1} -> COMPLETED
```

This is a MOCK end-to-end path, not a live agent; no Google Calendar or LLM planner is used.

## 4. Authentication (development only)

Not a production identity system. Its job: every decision is tied to an authenticated user, never
to a `user_id` sent by the client.

| Setting | Effect |
|---|---|
| `APP_ENV=dev` | enables `POST /dev/token`; otherwise that route returns 404 |
| `AUTH_MODE=optional` (default) | valid token → that user; **invalid token → 401**; no token → shared `dev-anonymous` |
| `AUTH_MODE=required` | no token → 401 (switch once the frontend sends tokens) |
| `DEV_AUTH_SECRET` | ≥ 32 chars; unset → random per start, so tokens reset on restart |

```bash
curl -s -X POST http://127.0.0.1:8000/dev/token -H 'Content-Type: application/json' -d '{"user_id":"alice"}'
# {"access_token":"v1....","token_type":"bearer","expires_in":28800}
curl -s -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/tasks/<task_id>
```

Tokens are HMAC-SHA256 signed (`v1.<claims>.<signature>`), expire after 8 h, and are never logged.
Every task route checks ownership; another user's task returns **404** (not 403, so existence is
not revealed). Ownership is in memory for now and moves to the task store's `task.user_id` when it exists.
Verified in Docker: alice GET → 200, bob GET → 404.

## 5. WebSocket `/ws/session`

Client → server (JSON text frames, ≤ 4 KiB each):

1. `{"type":"auth","token":"<token or null>"}`: must be first, within 5 s.
2. `{"type":"subscribe","task_id":"...","after_event_id":"<optional>"}`: only for your own tasks.
   The server replays that task's recent events (or only those after `after_event_id`), then streams
   new ones live.
3. `{"type":"unsubscribe","task_id":"..."}`: optional.

Server → client: **only** frozen `TaskEvent` v1.0.0 JSON, one per frame. No acks or other message
types, because the frontend validates every frame as a `TaskEvent`. Events are re-validated before
sending, other tasks' events are never sent, and duplicates per connection are dropped.

| Close code | Meaning | Client should |
|---|---|---|
| 4400 | malformed / oversized message | fix the request |
| 4401 | auth missing, invalid or too slow | get a new token |
| 4404 | unknown task or not yours (same answer) | stop subscribing to it |
| 4429 | more than 20 subscriptions | unsubscribe some |
| 4503 | event stream unavailable (no Redis / Redis down) | fall back to polling `GET /api/v1/tasks/{id}` |

On reconnect: auth, subscribe again (optionally with `after_event_id`), and `GET` the task to refresh
state. Clients dedupe by `event_id`, so replay is safe.

Known limits: the token is checked at connect only (an open socket outlives token expiry); each
socket holds one Redis connection while blocked, fine for development but not tuned for scale.

## 6. Events (Redis Streams)

| Stream | Written by | Read by |
|---|---|---|
| `ap:events` | `RedisStreamSink.publish` | `EventConsumer` groups (e.g. orchestrator) |
| `ap:task:<task_id>` | same MULTI/EXEC as above | `/ws/session` (replay + live) |
| `ap:events:dead` | `EventConsumer` | humans: invalid or unsupported-version events |

- **Publish** is at-least-once. If Redis is unavailable (0.5 s timeout), the event is queued in the
  outbox and `PublishDeferred` is raised, so the `ExecutionService` counts it in
  `publish_failures`. The gateway re-sends queued events every 2 s, **in order**.
- **Consume**: dedupe per consumer group by `event_id`; acknowledge only after the handler
  succeeded; a handler error leaves the event pending for redelivery; a restarted consumer re-processes
  its own unacked events first; `claim_stale` takes over a crashed consumer's events.
- With `PostgresDedupeStore`, the "processed" mark and the handler's state change commit in **one
  transaction**, so a duplicate delivery cannot repeat a domain action.
- Per-task order holds within a stream; run one consumer per group (or partition by task) if the
  handler depends on order.

Plugging into the execution service (Execution and Verification Layer):

```python
from services.gateway.events import RedisStreamSink, redis_from_env
service = ExecutionService(routers, RedisStreamSink(redis_from_env()))
```

## 7. Database and migrations

- Pool: `services/gateway/db.py` (psycopg 3 pool). Passwords are masked in logs (`accesspilot:***@`).
- Migrations: Alembic in `infra/migrations/`, plain SQL. Compose runs them via the `migrate` service.
- `0001_platform_events`: `platform.processed_event` (dedupe ledger), `platform.event_outbox`.
- The Planning and Orchestration Layer's task tables (`services/orchestrator/schema.sql`) are **not yet migrated**: waiting for
  `user_id` on `task`. The approval table already matches `ApprovalChecker`. See `infra/migrations/README.md`.

Manual commands (from repo root, on the host):

```bash
export DATABASE_URL=postgresql+psycopg://accesspilot:<password>@127.0.0.1:55432/accesspilot
alembic -c infra/alembic.ini upgrade head
alembic -c infra/alembic.ini current
```

## 8. Logging

One access line per request: `GET /health/ready 200 16.6ms request_id=...`. Method, route path,
status, duration and request id only. **Never** query strings, headers, bodies, tokens, prompts or
model outputs (tests enforce this). uvicorn's own access log is disabled (`--no-access-log`) because it
prints query strings. `X-Request-ID` is accepted if it is 8–64 safe characters, otherwise replaced,
and is always returned.

## 9. Model router

See [model-routing-evaluation.md](model-routing-evaluation.md) for rules, providers and the
evaluation plan. Short version: `router.infer(role, prompt, json_schema, privacy)`, where privacy
defaults to `private` = local only, and private content with no local model is **refused**, never
sent to the cloud.

## 10. Troubleshooting (problems actually hit)

| Symptom | Cause | Fix |
|---|---|---|
| `zsh: command not found: pytest` / `pip` | virtualenv not active in this terminal | `source .venv/bin/activate` |
| `curl` prints nothing right after `up` | gateway still starting | wait a few seconds; `docker compose -f infra/compose.yaml logs gateway` |
| no `accesspilot.access` lines in Docker logs | (fixed) logging was unconfigured | `configure_logging()` runs at import; set `LOG_LEVEL` if needed |
| `/health/ready` → 503 | a configured dependency is down | read `components`; e.g. `docker compose ... ps -a` |
| `migrate` exited non-zero; gateway never starts | migration failed | `docker compose -f infra/compose.yaml logs migrate` |
| Ollama `could not connect to ollama server` | server not running | `brew services start ollama` |
| Ollama HTTP 501 `structured output is unavailable` | this Ollama build/model lacks schema enforcement (seen: Ollama 0.40.19 + `gemma4:e4b`) | handled automatically: prompt-only schema + router validation (`enforcement=prompt`) |
| model health `model_not_installed` | model not pulled | `ollama pull <model>`; check `ollama list` |
| live health `ConnectError` from Docker | gateway container cannot reach host Ollama | check `OLLAMA_BASE_URL`; do **not** expose Ollama on all interfaces without a firewall decision |
| `git push` "no upstream branch" | branch not linked | `git push -u origin feat/yukta-platform` (once) |
| commit author email shows hostname or curly quotes | git identity unset / smart quotes | `git config --global user.email you@example.com` (no quotes), `git commit --amend --reset-author --no-edit` |

## 11. Open items / handoff

- **Planning and Orchestration Layer:** add `user_id` to `task`; then migration `0002` applies `schema.sql` unchanged. Gateway task
  routes will then call the durable orchestrator instead of `MemoryTaskStore`.
- **Accessible Client Layer:** in `openReconnectingSocket` `onopen`, send `auth` then `subscribe`; handle close codes above.
- **Execution and Verification Layer:** pass `RedisStreamSink(redis_from_env())` as the `EventSink`.
- **All layers:** review the `/health/ready` `components` addition and the shared `Dockerfile` changes.
