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

**Working demonstration (recorded):** a person speaks a task, reviews the Faster-Whisper transcript, and presses Start. Local **Gemma 4 E4B** proposes the plan. The user approves the calendar write. The deadline is read from the **mock student portal**. The event is created on the real **AccessPilot Test** Google Calendar, then checked by an independent Google read-back. The task is `COMPLETED` only after that check. The recording is in the [demo folder](https://drive.google.com/drive/u/2/folders/1SMPowsPQaI3CqbIB5d6KUmDA2D4rzt_y).

**Implemented:**

- Accessible React client with keyboard input, local Faster-Whisper recording, a separate browser-speech fallback, and screen-reader support
- `POST /api/v1/speech/transcribe`: local Whisper only. It does not create a task, call the planner, or touch Google Calendar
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
- Google Calendar adapter for one dedicated test calendar, used by the demonstration above and by the opt-in live tests
- Automated test suite (see [Testing](#testing-and-results))

**Also live-validated, on the mock calendar:**

- On 2026-12-11 the same Gemma 4 planner, through the gateway, reached `AWAITING_APPROVAL` on the mock testbed, created **exactly one** mock calendar event after approval, was independently verified, and reached `COMPLETED`. A repeated approval was refused and created no second event.

**Not done:**

- A target-user study has not been conducted. A pilot-ready study package (protocol, task script UT1–UT7, moderator guide, results schema, analysis and study-mode recording tools) is prepared and unrun; ethics/instructor approval is pending. See [Target-user study](#target-user-study).

## Architecture

```mermaid
flowchart TB
    classDef client fill:#E8F1FF,stroke:#2563EB,stroke-width:1.5px,color:#111827
    classDef gateway fill:#EDE9FE,stroke:#7C3AED,stroke-width:1.5px,color:#111827
    classDef planning fill:#ECFDF5,stroke:#059669,stroke-width:1.5px,color:#111827
    classDef safety fill:#FFF7ED,stroke:#EA580C,stroke-width:1.5px,color:#111827
    classDef execution fill:#FDF2F8,stroke:#DB2777,stroke-width:1.5px,color:#111827
    classDef recovery fill:#FEF2F2,stroke:#DC2626,stroke-width:1.5px,color:#111827
    classDef external fill:#F3F4F6,stroke:#4B5563,stroke-width:1.5px,color:#111827
    classDef state fill:#FEFCE8,stroke:#CA8A04,stroke-width:1.5px,color:#111827
    classDef infra fill:#F8FAFC,stroke:#64748B,stroke-width:1px,stroke-dasharray:4 3,color:#111827

    subgraph CLIENT["Accessible Client Layer"]
        VOICE["Voice input<br/>Microphone"]
        KEYBOARD["Keyboard input"]
        FALLBACK["Browser speech recognition<br/>separate fallback"]
        TRANSCRIPT["Transcript review/edit<br/>then Start task"]
        FEEDBACK["Status · plan · approval prompt<br/>verification result · escalation<br/>spoken and screen-reader output"]
        CONTROLS["User controls by voice or keyboard<br/>approve · pause · resume · stop · correct · status"]
    end

    subgraph PLATFORM["Gateway and Platform Layer"]
        SPEECH["Local Faster-Whisper<br/>POST /api/v1/speech/transcribe"]
        GATEWAY["FastAPI Gateway<br/>authentication · task isolation · task API"]
        ROUTER["Model Router<br/>local/cloud policy"]
        EVENTS["Redis Streams + /ws/session<br/>optional live step events"]
    end

    subgraph AGENT["AccessPilot Agent"]
        subgraph ORCHESTRATION["Planning and Orchestration"]
            PLANNER["Gemma 4 E4B planner<br/>proposes a structured plan only"]
            VALIDATOR["Deterministic plan validator<br/>allowlist · DAG · risk tiers · verify steps"]
            TASK["Task Manager<br/>state · plan versions · dispatch"]
            GATE["Safety / Approval Gate<br/>bound approval for every calendar write"]
        end
        subgraph EXECUTION["Execution and Verification"]
            EXECUTOR["Execution Router<br/>API → DOM → GUI"]
            JOURNAL["Write Journal<br/>idempotency keys"]
            VERIFIER["Independent Verifier<br/>read-back from external state"]
            RECOVERY["Recovery / Reconciliation<br/>re-read before any resend"]
        end
        subgraph STATES["Task state"]
            S_CREATED["CREATED"]
            S_AWAIT["AWAITING_APPROVAL"]
            S_EXEC["EXECUTING<br/>write, then verify step"]
            S_DONE["COMPLETED<br/>only after verified read-back"]
            S_ESC["ESCALATED<br/>user notified"]
        end
    end

    subgraph EXTERNAL["Controlled External Systems"]
        PORTAL["Student Portal<br/>controlled mock testbed"]
        MOCKCAL["Mock Calendar<br/>default"]
        GOOGLECAL["Google Calendar<br/>dedicated AccessPilot Test calendar, opt-in"]
    end

    DATABASE["PostgreSQL<br/>optional durable task state"]

    %% speech and task entry
    VOICE -->|"audio, after Stop"| SPEECH
    SPEECH -->|"text to edit"| TRANSCRIPT
    VOICE -.->|"optional"| FALLBACK
    FALLBACK -.->|"text to edit"| TRANSCRIPT
    KEYBOARD --> TRANSCRIPT
    TRANSCRIPT -->|"Start task: POST /api/v1/tasks"| GATEWAY
    CONTROLS -->|"control requests"| GATEWAY

    %% planning: the LLM only proposes
    GATEWAY --> TASK
    TASK -->|"instruction"| ROUTER
    ROUTER -->|"MODEL_MODE=live"| PLANNER
    PLANNER -->|"proposed plan"| VALIDATOR
    VALIDATOR -->|"validated plan"| TASK

    %% authorization and execution
    TASK --> GATE
    GATE -->|"dispatch only when AUTO_DISPATCH=1 and approval is valid"| EXECUTOR
    EXECUTOR --> JOURNAL
    EXECUTOR <-->|"read deadline"| PORTAL
    EXECUTOR -->|"approved write"| MOCKCAL
    EXECUTOR -.->|"approved write, opt-in"| GOOGLECAL

    %% independent verification and recovery
    EXECUTOR -->|"ids to look up, not proof"| VERIFIER
    MOCKCAL -->|"independent read"| VERIFIER
    GOOGLECAL -.->|"independent read"| VERIFIER
    VERIFIER -->|"verified"| S_DONE
    VERIFIER -->|"uncertain"| RECOVERY
    RECOVERY -->|"re-read external state"| VERIFIER
    RECOVERY -.->|"only if read-back proves absent:<br/>one resend, same idempotency key"| EXECUTOR
    RECOVERY -->|"cannot confirm"| S_ESC

    %% task state
    TASK -.->|"owns"| S_CREATED
    S_CREATED --> S_AWAIT
    S_AWAIT -->|"valid approval"| S_EXEC
    S_EXEC --> S_DONE
    S_EXEC --> S_ESC

    %% feedback loop and optional infrastructure
    TASK -.-> DATABASE
    EXECUTOR -.->|"step events"| EVENTS
    GATEWAY -.->|"task status by polling"| FEEDBACK
    EVENTS -.->|"live updates"| FEEDBACK
    FEEDBACK -.->|"user decides"| CONTROLS

    class VOICE,KEYBOARD,FALLBACK,TRANSCRIPT,FEEDBACK,CONTROLS client
    class GATEWAY,SPEECH,ROUTER gateway
    class PLANNER,VALIDATOR,TASK planning
    class GATE safety
    class EXECUTOR,JOURNAL,VERIFIER execution
    class RECOVERY recovery
    class PORTAL,MOCKCAL,GOOGLECAL external
    class S_CREATED,S_AWAIT,S_EXEC,S_DONE,S_ESC state
    class EVENTS,DATABASE infra
    style AGENT fill:#F8FAFC,stroke:#0F172A,stroke-width:3px,color:#0F172A
```

AccessPilot is a manager-style agent. It receives a user goal, obtains a structured plan from the LLM, validates that plan deterministically, requests approval for risky actions, executes only approved steps, independently verifies the external result, and recovers or escalates when the outcome is uncertain. User controls and status updates form a continuous loop through the accessible client.

**Diagram notes**

- The thick box is the **AccessPilot Agent**: planner, validator, task manager, safety gate, execution router, write journal, verifier, and recovery. The LLM sits inside it but only proposes a plan; it never calls a calendar.
- Solid arrows are synchronous control or data flow. Dashed arrows are optional infrastructure, opt-in paths, or asynchronous status and event flow.
- The safety gate does not authorize writes on its own: a calendar write runs only after a valid approval bound to the user, step, plan version, arguments and expiry, and only when `AUTO_DISPATCH=1`. Read-only steps need no approval.
- Recovery never retries a write blindly. It reads the external system again; it resends once, with the same idempotency key, only when that read proves nothing was written. If the outcome still cannot be confirmed, the task is `ESCALATED` and the user is told.
- Verification runs as a separate verify step while the task is `EXECUTING`. The schema also defines `VERIFYING` and `READY`; the current backend does not stop in `VERIFYING`, and shows `READY` only briefly after approval. Pause, stop and correction move a task to `PAUSED` or `CANCELLED`.
- The student portal is a controlled mock testbed. The mock calendar is the default; Google Calendar is used only with `ACCESSPILOT_LIVE_GOOGLE=1`. With `MODEL_MODE=mock`, a deterministic planner replaces Gemma 4 and the same validation applies.
- PostgreSQL and Redis are optional. Without Redis, the client gets all status by polling.

### User interaction and feedback loop

```mermaid
sequenceDiagram
    autonumber
    actor User as User (voice or keyboard)
    participant Client as Accessible client
    participant Gateway as Gateway
    participant Agent as AccessPilot Agent

    User->>Client: Speak or type the goal
    Client->>Gateway: Audio to local Faster-Whisper
    Gateway-->>Client: Transcript to review and edit
    User->>Client: Start task
    Client->>Gateway: POST /api/v1/tasks
    Gateway->>Agent: Plan, validate, dispatch read-only steps
    loop Until COMPLETED, ESCALATED, failed or stopped
        Client->>Gateway: GET /api/v1/tasks/{id} (optional live events via /ws/session)
        Gateway-->>Client: Status, plan, approval prompt, verification result or escalation
        Client-->>User: Spoken and screen-reader announcement
        alt Approve or reject
            User->>Client: Approve or reject the calendar write
            Client->>Gateway: POST /api/v1/tasks/{id}/confirmations/{step_id}
            Gateway->>Agent: Record bound approval, then dispatch
        else Pause, resume, stop or correct
            User->>Client: Control by voice or keyboard
            Client->>Gateway: POST /api/v1/tasks/{id}/interrupt
            Gateway->>Agent: Update task state
        else What happened?
            User->>Client: Status request
            Client->>Gateway: GET /api/v1/tasks/{id}/summary
            Gateway-->>Client: Summary built from the task record
        end
    end
```

| Path | Component |
|---|---|
| `frontend/` | Accessible client: React UI, Faster-Whisper recording, browser-speech fallback, keyboard input |
| `services/gateway`, `services/model_router`, `infra/` | Gateway: authentication, HTTP API, model router, optional PostgreSQL and Redis |
| `services/speech_intent`, `services/orchestrator` | Local Whisper transcription, intent rules, Gemma 4 planner, deterministic validation, task state, approvals, corrections |
| `services/execution`, `services/verifier`, `services/recovery` | Adapters, API/DOM/GUI routing, write journal, recovery, independent verification |
| `testbed/`, `experiments/` | Mock portal and calendar, fault studies, voice experiments, realistic-task trials |
| `shared/` | Frozen v1 schemas (API and event contracts in `docs/`) |

Details: [`docs/architecture.md`](docs/architecture.md), [`docs/state-and-safety.md`](docs/state-and-safety.md).

## End-to-end workflow

```text
Speech or typed instruction
→ Faster-Whisper transcript, when the microphone is used; the person can edit it
→ Gemma 4 structured plan
→ deterministic plan validation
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
- Ambiguous requests (two courses, or no single matching assignment) fail safely and write nothing. The system does not ask a follow-up clarification question.
- Credentials and tokens are never committed; OAuth files are refused if placed inside the repository.

## Working demonstration

Instruction used for the recorded demonstration:

```text
Read my CS 601 assignment deadline and add it to my calendar.
```

```text
Faster-Whisper transcript, reviewed in the instruction box
→ Gemma 4 E4B plan
→ read the CS 601 deadline from the mock student portal
→ AWAITING_APPROVAL
→ user approves
→ one event on the real AccessPilot Test Google Calendar
→ independent Google read-back
→ COMPLETED
```

That path is a demonstration. It is not a user study, and it is not the 400-trial reliability study.

An earlier run on 2026-12-11 used the same planner and instruction against the **mock calendar** only: one verified event, and a second approval created no duplicate.

For the demonstration, run Ollama with **`OLLAMA_THINK=false`** and **`PLANNER_TIMEOUT_S=90`**. The planner default is 20 seconds. With thinking left on, one plan took about 29 seconds and was refused. Warm the model once before the first request. A cold load can take longer than the default timeout.

## Google Calendar integration

- Writes go only to a **dedicated test calendar** whose name contains **`AccessPilot Test`**; `primary` is refused.
- OAuth client and token files must stay **outside the repository**.
- Enabled only with `ACCESSPILOT_LIVE_GOOGLE=1`; without it, mock mode is used exactly as before.
- Every Google write requires approval, regardless of `ACCESSPILOT_ALLOW_T1_WRITES`.
- The deadline is still read from the mock student portal. Google Calendar is the external integration.
- Live tests are **opt-in** and skip with a reason when credentials are missing. They are not part of the default `pytest` run.
- Opt-in `pytest tests/live`: **2 passed in 9.47 seconds**. One test creates, verifies, updates, restores, and deletes an event on the test calendar. The other runs one approved gateway task, checks that a second dispatch does not add an event, and deletes that event. After cleanup, a read of the test calendar found **0 events** remaining.
- Offline tests still use a fake Google API. Those are not this live result.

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
MODEL_MODE=live LOCAL_MODEL=gemma4:e4b OLLAMA_THINK=false PLANNER_PRIVACY=private PLANNER_TIMEOUT_S=90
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

Non-live run on 2026-12-13 (`ACCESSPILOT_LIVE_GOOGLE` unset): **608 passed, 0 failed, 56 skipped** in 20.12s. The two Google live tests skipped and did not create events. Other skips need PostgreSQL, Redis test packages, a live Ollama flag, or Playwright Chromium. Frontend unit tests the same day: **151 passed**. Frontend Playwright end-to-end tests were not part of that run.

Covered: planner validation, gateway behavior, execution, verification, idempotency, approval, timeout and uncertain-write handling, ownership isolation between users. Live integrations (PostgreSQL, Ollama, Google Calendar) are opt-in.

## Evaluation status

Real integrations, mock systems, and synthetic scores are separate. A mock result is not a Google result. A text score is not a speech score. The recorded demonstration is not a user study.

| Experiment | What it used | Result | Details |
|---|---|---|---|
| Google Calendar live tests | Real test calendar, then cleanup | **2 passed in 9.47s**. **0 events** left on the calendar | [`tests/live/`](tests/live/) |
| Realistic failure trials (3 instructions, one run each, 2026-12-13) | Live Gemma 4, mock portal seed 1, mock calendar. No approval sent | All three `FAILED` on the deadline read. **0 events, 0 write attempts, 0 false completions** | [`experiments/realistic_tasks/results/20261213T201814Z/`](experiments/realistic_tasks/results/20261213T201814Z/) |
| Verification (400 trials: 5 systems × 8 faults × 10 seeds) | Mock testbed only | Without verification: 30 false "done", 29 duplicates of 80. With verification: **0 and 0**, 70/80 success | [`docs/testbed-results.md`](docs/testbed-results.md) |
| Selective correction (Thu 4 pm → Fri 5 pm) | Simulated traces, no live model | Restart: 2 events, 2 repeated actions. Selective: **1 event, 0 repeated** | [`services/orchestrator/correction_eval.py`](services/orchestrator/correction_eval.py) |
| Command understanding (50 text commands, 25 plans, ×3) | Synthetic text, not audio | Keyword rules 38/50 · Gemma 4 E4B (local) **49/50**, 22/25 plans · GPT-OSS-20B 48/50, 21/25 | [`docs/model-routing-evaluation.md`](docs/model-routing-evaluation.md) |
| Voice pipeline check (8 synthetic clips) | macOS `say` clips, not people | Pipeline check only, not a model comparison | [`experiments/voice/README.md`](experiments/voice/README.md) |

### Realistic-task trials

Three instructions that should not create an event were sent to live Gemma 4. The portal was reset to seed 1 before each trial. The calendar was the mock testbed. `ACCESSPILOT_LIVE_GOOGLE` was not set. No approval was sent.

| Instruction | Final status | Events |
|---|---|---|
| Read my STAT 510 assignment deadline and add it to my calendar. | `FAILED` (two STAT 510 assignments; the read does not guess) | 0 |
| Add a reminder for my next assignment. | `FAILED` (no course, four assignments) | 0 |
| Read my CS 612 assignment deadline and add it to my calendar. | `FAILED` (CS 612 is not in seed 1) | 0 |

Gemma did propose a calendar write for the two named courses. Those write steps stayed pending because the read failed, so nothing was sent to the calendar. Summary, task records, and the isolation check: [`summary.md`](experiments/realistic_tasks/results/20261213T201814Z/summary.md), [`trials.json`](experiments/realistic_tasks/results/20261213T201814Z/trials.json), [`metadata.json`](experiments/realistic_tasks/results/20261213T201814Z/metadata.json).

Ambiguous tasks currently **fail safely**. They do not ask an interactive clarification question.

### Not conducted

A **target-user study has not been conducted.** No participant data exists. The real-workflow study package is described in [Target-user study](#target-user-study); the demo-mode accessibility protocol for the client is [`frontend/docs/user-study-protocol.md`](frontend/docs/user-study-protocol.md).

## Target-user study

A pilot-ready study package evaluates the real workflow (voice instruction through local Faster-Whisper → transcript review → Gemma 4 plan → approval → execution → independent verification → COMPLETED or safe failure) with 5–8 assistive-technology users, in a test environment only (mock student portal and calendar; no participant accounts, credentials or personal data). Seven tasks cover a successful task, correction, pause/resume, stop, an ambiguous request, a timeout after save (no duplicate) and a "What happened?" question. **No sessions have been conducted and no results exist.**

Analysis, once real data exists: `PYTHONPATH=. python -m experiments.user_study.analyze experiments/user_study/data/results.csv --out experiments/user_study/data/summary` (reports completion, safe failure, false completion, duplicates, time, correction, approval, transcript correction and ease rating, overall and per task; with no data it says so).

| Item | Status |
|---|---|
| Protocol | Prepared ([`docs/user-study/protocol.md`](docs/user-study/protocol.md)) |
| Task script (UT1–UT7) | Prepared ([participant sheet](docs/user-study/participant-task-sheet.md), [moderator guide](docs/user-study/moderator-guide.md)) |
| Data schema | Implemented ([`results-schema.md`](docs/user-study/results-schema.md), validator in `experiments/user_study/schema.py`) |
| Analysis script | Implemented (`experiments/user_study/analyze.py`) |
| Study-mode session recording | Implemented (`experiments/user_study/session_record.py`, only with `ACCESSPILOT_STUDY_MODE=1`) |
| Ethics / instructor approval | **Pending** |
| Participants | Not yet recruited |
| Sessions | Not yet conducted |
| Results | Not yet available |

## Demo video

[Faster-Whisper → Gemma 4 → Google Calendar demonstration](https://drive.google.com/drive/u/2/folders/1SMPowsPQaI3CqbIB5d6KUmDA2D4rzt_y)

The recording is in that Google Drive folder. It is not stored in this repository.

## Limitations

- The assignment deadline in every demonstration and trial comes from the mock student portal, not from a live campus system.
- Assignment selection supports one course code (for example "CS 601"). Several assignments in that course are not disambiguated.
- Ambiguous requests fail safely. The product does not ask a clarification question and then continue.
- Corrections use deterministic replanning, not the LLM.
- In-memory journals and approval ledgers are not durable across restarts (use PostgreSQL for that).
- Live Google Calendar requires OAuth setup and a dedicated test calendar whose name contains "AccessPilot Test".
- Faster-Whisper audio is sent to the local gateway and is not stored. The browser-speech fallback is separate and can use the browser vendor's service.
- A target-user study has not been conducted.

## Documentation

- **Contracts:** [`api-contracts`](docs/api-contracts.md) · [`event-contracts`](docs/event-contracts.md)
- **Design:** [`architecture`](docs/architecture.md) · [`state-and-safety`](docs/state-and-safety.md)
- **Runbooks:** [`platform`](docs/platform-runbook.md) · [`orchestrator`](docs/orchestrator-runbook.md) · [`execution`](docs/execution-runbook.md) · [`google-calendar-setup`](docs/google-calendar-setup.md)
- **Results:** [`testbed-results`](docs/testbed-results.md) · [`model-routing-evaluation`](docs/model-routing-evaluation.md) · [`model-selection-log`](docs/model-selection-log.md) · [`realistic-task trials`](experiments/realistic_tasks/results/20261213T201814Z/summary.md)
- **User study:** [`protocol`](docs/user-study/protocol.md) · [`participant task sheet`](docs/user-study/participant-task-sheet.md) · [`moderator guide`](docs/user-study/moderator-guide.md) · [`results schema`](docs/user-study/results-schema.md)
- **Process:** [`integration-checklist`](docs/integration-checklist.md) · [`test-plan`](docs/test-plan.md) · [`feature-backlog`](docs/feature-backlog.md) · [`meetings/`](meetings/README.md)

Contributors: read [`CLAUDE.md`](CLAUDE.md) and the `team/<layer>/CLAUDE.md` brief for the layer being changed. `shared/schemas.py` and the API and event contracts are frozen; a change needs review by every layer. Never commit credentials, recordings or real user data.
