# AccessPilot AI

A voice-first agent that carries out multi-step digital tasks for people who cannot rely on a screen, and reports "done" only after checking the real result.

CMPE 295A/B, San José State University · Advisor: Kaikai Liu, Ph.D.
Team: Revati Dharmadhikari · Ramya Gopalaswamy · Disha Vijaysinh Jadav · Yukta Pramod Padgaonkar

## What it does

Example: *"Add my assignment deadline from the student portal to my calendar with a reminder two days before."*

1. The goal becomes a step-by-step plan stored in a saved task state.
2. Risky steps ask the user for approval.
3. Each step runs through the API first, then the web page, then the visual interface.
4. A separate verifier reads the calendar back. Only then is the task reported "done"; otherwise "not confirmed".
5. The user can pause, stop, ask "what happened?" or correct a detail at any time, by voice or keyboard.

**Research focus:** how reliably open-weight voice models understand short control commands ("stop", "pause", "no, actually Thursday") while a task is running, and how speech errors turn into wrong actions.

## Status (December 2026)

| Area | State |
|---|---|
| Accessible client (React, screen reader, keyboard) | Working: demo mode and gateway mode |
| Gateway, auth, per-user isolation, WebSocket | Working |
| Task manager: durable state, pause, approval, selective correction | Working |
| Execution router + verifier + write journal | Working on the mock testbed |
| PostgreSQL, Redis Streams, Docker Compose | Working |
| Model router (local / hosted, privacy rules) | Working; planner is rule-based |
| Voice evaluation harness; M1, M1-F, E1 | Working; pipeline check on synthetic clips only |
| **Gateway → execution dispatch** | **Not yet**: the service is built and health-checked but not triggered |
| Live Google Calendar, LLM planner, user study | 295B |

Backend: 550 tests pass, 31 skipped with recorded reasons.

## Research questions

- **RQ1:** Where does a modular voice pipeline (speech recognition, then intent) differ from an audio-native model, and at what latency and compute cost?
- **RQ2:** Can task state help detect STOP/PAUSE faster without more false stops? *(hypothesis)*
- **RQ3:** How often do misheard or revised commands cause wrong calendar changes, duplicates or false "done"?

## Results so far

All on mock or synthetic data, on one machine.

| Experiment | Result | Details |
|---|---|---|
| Verification (400 trials: 5 systems × 8 faults × 10 seeds) | Without verification: 30 false "done", 29 duplicates of 80. With verification: **0 and 0**, 70/80 success | [`docs/testbed-results.md`](docs/testbed-results.md) |
| Selective correction (Thu 4 pm → Fri 5 pm) | Restart: 2 events, 2 repeated actions. Selective: **1 event, 0 repeated** | [`services/orchestrator/correction_eval.py`](services/orchestrator/correction_eval.py) |
| Command understanding (50 text commands, 25 plans, ×3) | Keyword rules 38/50 · Gemma 4 E4B (local) **49/50**, 22/25 plans · GPT-OSS-20B 48/50, 21/25 · Gemini not measured | [`docs/model-routing-evaluation.md`](docs/model-routing-evaluation.md) |
| Voice pipeline check (8 synthetic clips) | M1 4/8, about 0.9 s. **Not a comparison**: E1 was tuned on these clips | [`experiments/voice/README.md`](experiments/voice/README.md) |

Next: M1 vs E1 on the 21 recorded pilot clips.

## Architecture

```
Client (voice + keyboard) → Gateway → Task manager → Safety gate → Execution router → Verifier → task state
                                         ↑ Model router (local / hosted)        API → browser → GUI
Redis events · PostgreSQL · Docker
```

Details: [`docs/architecture.md`](docs/architecture.md), [`docs/state-and-safety.md`](docs/state-and-safety.md).

## Repository layout

| Path | Component | What |
|---|---|---|
| `frontend/` | Accessible Client Layer | React accessible client: voice input, keyboard input, screen-reader UI |
| `services/gateway`, `services/model_router`, `infra/` | Gateway and Platform Layer | Authentication, HTTP API, WebSocket, database, Redis, model-router startup, Docker, migrations |
| `services/speech_intent`, `services/orchestrator` | Planning and Orchestration Layer | Intent parsing, LLM planner, task state, plan validation, approvals, corrections, dispatch |
| `services/execution`, `services/verifier`, `services/recovery` | Execution and Verification Layer | Execution adapters, API/DOM/GUI routing, write journal, recovery, independent verification |
| `testbed/`, `experiments/` | Evaluation and Research Layer | Mock portal + calendar with seeded faults, experiments, metrics, model comparisons, user study |
| `shared/` | Shared Contracts | Frozen v1 schemas; API and event contracts in `docs/` |
| `docs/`, `meetings/`, `research-docs/` | Documentation | Design, runbooks, notes |

## Quick start

Requires Python 3.10+ and Node 20+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-platform.txt -r requirements-execution.txt
PYTHONPATH=. pytest -q
```

| Run | Command | Guide |
|---|---|---|
| Full stack (Postgres, Redis, gateway, testbed) | `docker compose -f infra/compose.yaml up --build -d` | [`docs/platform-runbook.md`](docs/platform-runbook.md) |
| Client | `cd frontend && npm install && npm run dev` → http://127.0.0.1:5173 | [`frontend/README.md`](frontend/README.md) |
| Mock testbed | `PYTHONPATH=. uvicorn testbed.app:app --port 8100` | [`testbed/README.md`](testbed/README.md) |

## Reproducing the results

```bash
PYTHONPATH=. python -m testbed.evaluate --seeds 10 --out /tmp/testbed            # 400-trial verification study
PYTHONPATH=. python -m pytest tests/test_correction_eval.py -v                    # correction experiment
PYTHONPATH=. python -m experiments.voice.eval.check_system M1 --manifest experiments/voice/end_to_end/smoke/tts_smoke.jsonl
```

Model evaluation: [`services/model_router/evaluation/README.md`](services/model_router/evaluation/README.md).
Voice runs need `faster-whisper` and `webrtcvad-wheels`; see [`experiments/voice/README.md`](experiments/voice/README.md).

## Documentation

- **Contracts:** [`api-contracts`](docs/api-contracts.md) · [`event-contracts`](docs/event-contracts.md)
- **Design:** [`architecture`](docs/architecture.md) · [`state-and-safety`](docs/state-and-safety.md)
- **Runbooks:** [`platform`](docs/platform-runbook.md) · [`orchestrator`](docs/orchestrator-runbook.md) · [`execution`](docs/execution-runbook.md)
- **Results:** [`testbed-results`](docs/testbed-results.md) · [`model-routing-evaluation`](docs/model-routing-evaluation.md) · [`model-selection-log`](docs/model-selection-log.md)
- **Process:** [`integration-checklist`](docs/integration-checklist.md) · [`test-plan`](docs/test-plan.md) · [`feature-backlog`](docs/feature-backlog.md) · [`meetings/`](meetings/README.md)

## Current Limitations

- No live end-to-end agent yet: the gateway does not trigger execution.
- All experiments use a mock portal and calendar, or synthetic text and audio.
- Voice results so far are pipeline checks, not a model comparison.
- No live Google Calendar in demos; no full-duplex voice; no user study yet.

## Working in this repo

Read [`CLAUDE.md`](CLAUDE.md) and the `team/<layer>/CLAUDE.md` brief for the layer you are changing. Keep a change inside that layer's folders. `shared/schemas.py`, `docs/api-contracts.md` and `docs/event-contracts.md` are frozen Shared Contracts; a change needs review by every layer. Never commit credentials, recordings or real user data.
