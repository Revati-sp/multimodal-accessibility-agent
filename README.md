# AccessPilot AI

A voice-first multimodal accessibility agent that carries out multi-step digital tasks for people who cannot rely on a screen, and reports completion **only after independently verifying the external result**.

CMPE 295A/B, San José State University · Advisor: Kaikai Liu, Ph.D.
Team: Revati Dharmadhikari · Ramya Gopalaswamy · Disha Vijaysinh Jadav · Yukta Pramod Padgaonkar

# Business Solution

https://github.com/user-attachments/assets/bc0dc000-ae71-4863-826c-eb9cb4755649


## Project overview

A user speaks or types a goal, for example *"Read my CS 601 assignment deadline and add it to my calendar."* AccessPilot turns it into a structured plan, asks for approval before any change to the user's data, executes each step through the most reliable route (API, then web page, then visual interface), and then reads the external system back through a separate path. The task is reported as done only when that read-back confirms the change; otherwise the user hears "not confirmed". The user can pause, stop, ask "what happened?" or correct a detail at any time, by voice or keyboard.

**Research focus:** how reliably open-weight voice and language models understand short control commands while a task is running, and how understanding errors turn into wrong, duplicated or falsely confirmed actions.

## Current implementation status

**Implemented (automated tests, offline):**

- Accessible React client with keyboard input, browser speech input and screen-reader support
- Gateway with authentication and per-user task isolation
- Task state, durable (PostgreSQL) or in-memory
- Safety gate and approval workflow (approval bound to user, step, plan version, arguments and expiry)
- Automatic gateway-to-execution dispatch (opt-in, `AUTO_DISPATCH=1`)
- Pause, resume, stop and correction handling
- API / DOM / GUI execution routing
- Idempotent write journal
- Independent read-back verification
- Mock student portal and mock calendar with seeded faults
- LLM-generated structured plans with strict deterministic validation, through the model router
- Google Calendar adapter, connected to the gateway flow and tested against an offline fake of the Google API
- Automated test suite (see [Testing](#testing-and-results))

**Live-validated:**

- The real **Gemma 4 E4B** planner (local, through Ollama) was run through the gateway on the mock testbed (2026-12-11): the task reached `AWAITING_APPROVAL`, created **exactly one** mock calendar event after approval, was independently verified, and reached `COMPLETED`. A repeated approval was refused and created no second event.

**Pending:**

- **Real Google Calendar validation.** The Google path is implemented and tested against a fake API; a run against a real dedicated test calendar is pending OAuth setup of the test account. It is **not** claimed to work live yet.
- Realistic task evaluation, target-user study, demo video and final evaluation results (see [Evaluation status](#evaluation-status)).

## Architecture

```mermaid
flowchart TD
    A["Voice or keyboard input"] --> B["Accessible Client Layer"]
    B --> C["Gateway and Platform Layer"]
    C --> D["Planning and Orchestration Layer"]
    D --> E["Safety gate and approval"]
    E --> F["Execution and Verification Layer"]
    F --> G["Student portal"]
    F --> H["Mock calendar or Google Calendar"]
    H --> I["Independent read-back verifier"]
    I --> J["Verified task state"]
```

The **Accessible Client Layer** captures voice or keyboard input and speaks only truthful status. The **Gateway and Platform Layer** authenticates the user, stores tasks and starts the model router. The **Planning and Orchestration Layer** asks the LLM for a plan, validates it deterministically, keeps task state and decides what may run next. The **safety gate** holds every calendar write until the user approves it. The **Execution and Verification Layer** performs the step and then confirms the result through a read path separate from the one that wrote it; only that confirmation moves the task to a verified state.

| Path | Component |
|---|---|
| `frontend/` | Accessible Client Layer: React client, voice input, keyboard input, screen-reader UI |
| `services/gateway`, `services/model_router`, `infra/` | Gateway and Platform Layer: authentication, HTTP API, WebSocket, database, Redis, model router, Docker, migrations |
| `services/speech_intent`, `services/orchestrator` | Planning and Orchestration Layer: intent parsing, LLM planner, plan validation, task state, approvals, corrections, dispatch |
| `services/execution`, `services/verifier`, `services/recovery` | Execution and Verification Layer: adapters, API/DOM/GUI routing, write journal, recovery, independent verification |
| `testbed/`, `experiments/` | Evaluation and Research Layer: mock portal and calendar with seeded faults, experiments, metrics, model comparisons |
| `shared/` | Shared Contracts: frozen v1 schemas (API and event contracts in `docs/`) |

Details: [`docs/architecture.md`](docs/architecture.md), [`docs/state-and-safety.md`](docs/state-and-safety.md).

## End-to-end workflow

```text
Voice/text instruction
→ LLM-generated structured plan
→ plan validation
→ approval request
→ execution
→ independent read-back
→ VERIFIED/COMPLETED
```

An adapter reporting success is **not** treated as completion. A step becomes `VERIFIED` only when an independent read of the external system matches the intended change, and the task becomes `COMPLETED` only when every active step is verified.

## Safety guarantees

- LLMs propose plans; they never execute tools or call external systems directly.
- Only allowlisted actions and applications are accepted; plans are checked for known dependencies, no cycles, step and retry limits, and valid risk tiers.
- Calendar writes require approval; a plan cannot lower a write below the tier that needs it.
- Every write must depend on a read and must have a verification step.
- Verification is independent of the write path.
- Idempotency keys and the write journal prevent duplicate writes, including after a re-dispatch.
- Uncertain outcomes (for example a timeout after save) are reconciled by read-back or escalated; they are never blindly retried.
- Ambiguous requests (two courses, no unique assignment) fail safely and write nothing.
- Credentials and tokens are never committed; OAuth files are refused if placed inside the repository.

## Real LLM demo

```text
Read my CS 601 assignment deadline and add it to my calendar.
```

Observed on 2026-12-11 (local Gemma 4 E4B, mock student portal and mock calendar):

```text
Gemma 4 E4B plan
→ read CS 601 deadline
→ AWAITING_APPROVAL
→ approve
→ create one calendar event
→ independent verification
→ COMPLETED
```

For the demo, run Ollama with **`OLLAMA_THINK=false`** (with thinking on, planning took about 29 s, over the 20 s planner timeout, and the task was safely refused) and **warm the model up once** before the first request (loading takes about 13 s).

## Google Calendar integration

- Writes go only to a **dedicated test calendar** whose name contains **`AccessPilot Test`**; `primary` is refused.
- OAuth client and token files must stay **outside the repository**.
- Enabled only with `ACCESSPILOT_LIVE_GOOGLE=1`; without it, mock mode is used exactly as before.
- Every Google write requires approval, regardless of `ACCESSPILOT_ALLOW_T1_WRITES`.
- The deadline is still read from the mock student portal (the controlled source); Google Calendar is the external integration.
- Live tests are **opt-in** and skip with a reason when credentials are missing. The gateway live test creates one event, verifies it by an independent Google read, re-dispatches without creating a duplicate, and deletes the event.

Setup: [`docs/google-calendar-setup.md`](docs/google-calendar-setup.md) · Tests: [`tests/live/test_google_calendar_live.py`](tests/live/test_google_calendar_live.py), [`tests/live/test_gateway_google_live.py`](tests/live/test_gateway_google_live.py)

## Quick start

Requires Python 3.10+ and Node 20+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-platform.txt -r requirements-execution.txt
PYTHONPATH=. pytest -q -rs                                   # full suite, no credentials needed
```

Mock end-to-end flow (two terminals):

```bash
PYTHONPATH=. uvicorn testbed.app:app --port 8100              # mock student portal + calendar
curl -X POST http://127.0.0.1:8100/__testbed/reset -H 'Content-Type: application/json' -d '{"seed":1}'
```

```bash
APP_ENV=dev AUTO_DISPATCH=1 ACCESSPILOT_ALLOW_IN_MEMORY=1 ACCESSPILOT_ALLOW_T1_WRITES=0 \
ACCESSPILOT_TESTBED_URL=http://127.0.0.1:8100 \
PYTHONPATH=. uvicorn services.gateway.main:app --port 8101
```

Live LLM planner (local Ollama): add to the gateway command

```bash
MODEL_MODE=live LOCAL_MODEL=gemma4:e4b OLLAMA_THINK=false PLANNER_PRIVACY=private
```

after `ollama serve` and `ollama pull gemma4:e4b`.

Optional Google Calendar mode: export the variables from [`docs/google-calendar-setup.md`](docs/google-calendar-setup.md) (`ACCESSPILOT_GOOGLE_CALENDAR_ID`, `GOOGLE_CALENDAR_CREDENTIALS_PATH`, `GOOGLE_CALENDAR_TOKEN_PATH`) and add `ACCESSPILOT_LIVE_GOOGLE=1`.

| Run | Command | Guide |
|---|---|---|
| Client | `cd frontend && npm install && npm run dev` → http://127.0.0.1:5173 | [`frontend/README.md`](frontend/README.md) |
| Full stack (Postgres, Redis, gateway, testbed) | `docker compose -f infra/compose.yaml up --build -d` | [`docs/platform-runbook.md`](docs/platform-runbook.md) |

## Testing and results

```bash
PYTHONPATH=. pytest -q -rs
```

Latest run on this branch: **632 passed, 33 skipped** (backend and experiment harness; skipped tests need PostgreSQL, a live model or Google credentials, and print the reason). Frontend tests run separately (see [`frontend/README.md`](frontend/README.md)).

Covered: planner validation, gateway behavior, execution, verification, idempotency, approval, timeout and uncertain-write handling, ownership isolation between users. Live integrations (PostgreSQL, Ollama, Google Calendar) are opt-in.

## Evaluation status

Results so far (mock or synthetic data, one machine):

| Experiment | Result | Details |
|---|---|---|
| Verification (400 trials: 5 systems × 8 faults × 10 seeds) | Without verification: 30 false "done", 29 duplicates of 80. With verification: **0 and 0**, 70/80 success | [`docs/testbed-results.md`](docs/testbed-results.md) |
| Selective correction (Thu 4 pm → Fri 5 pm) | Restart: 2 events, 2 repeated actions. Selective: **1 event, 0 repeated** | [`services/orchestrator/correction_eval.py`](services/orchestrator/correction_eval.py) |
| Command understanding (50 text commands, 25 plans, ×3) | Keyword rules 38/50 · Gemma 4 E4B (local) **49/50**, 22/25 plans · GPT-OSS-20B 48/50, 21/25 | [`docs/model-routing-evaluation.md`](docs/model-routing-evaluation.md) |
| Voice pipeline check (8 synthetic clips) | Pipeline check only, not a model comparison | [`experiments/voice/README.md`](experiments/voice/README.md) |

Remaining:

- Real Google Calendar live validation
- Realistic task evaluation
- Small target-user study
- Final demo video
- Final evaluation results

## Demo video

Coming soon: a short video showing the voice command, LLM plan, approval, Google Calendar write, independent verification, and final COMPLETED state.

## Limitations

- Assignment selection currently supports a course code only (for example "CS 601"); a course with several assignments is not resolved.
- Ambiguous requests fail safely instead of asking a clarification question.
- Corrections use deterministic replanning, not the LLM.
- In-memory journals and approval ledgers are not durable across restarts (use PostgreSQL for that).
- Live Google Calendar requires separate OAuth setup with a dedicated test account.
- Browser speech input depends on the browser's speech recognition support.

## Documentation

- **Contracts:** [`api-contracts`](docs/api-contracts.md) · [`event-contracts`](docs/event-contracts.md)
- **Design:** [`architecture`](docs/architecture.md) · [`state-and-safety`](docs/state-and-safety.md)
- **Runbooks:** [`platform`](docs/platform-runbook.md) · [`orchestrator`](docs/orchestrator-runbook.md) · [`execution`](docs/execution-runbook.md) · [`google-calendar-setup`](docs/google-calendar-setup.md)
- **Results:** [`testbed-results`](docs/testbed-results.md) · [`model-routing-evaluation`](docs/model-routing-evaluation.md) · [`model-selection-log`](docs/model-selection-log.md)
- **Process:** [`integration-checklist`](docs/integration-checklist.md) · [`test-plan`](docs/test-plan.md) · [`feature-backlog`](docs/feature-backlog.md) · [`meetings/`](meetings/README.md)

Contributors: read [`CLAUDE.md`](CLAUDE.md) and the `team/<layer>/CLAUDE.md` brief for the layer being changed. `shared/schemas.py` and the API and event contracts are frozen; a change needs review by every layer. Never commit credentials, recordings or real user data.
