# Disha's controlled testbed (MOCK ONLY)

A mock student portal and a mock calendar (REST API + HTML UI) that share **one authoritative
state** (`testbed/state.py`), with seeded fault injection for scenarios S1–S8. Nothing here
talks to Google or any real service. `services/execution/mock.py` remains a separate unit-test
fixture.

## Run

```bash
source .venv/bin/activate
PYTHONPATH=. uvicorn testbed.app:app --host 127.0.0.1 --port 8100
# reset to a scenario + seed (evaluator/harness only)
curl -s -X POST http://127.0.0.1:8100/__testbed/reset -H 'Content-Type: application/json' -d '{"seed":3,"scenario":"S7"}'
```

Pages: `/portal`, `/calendar`. Calendar REST: `/calendar/api/events[/{id}]`.
Ground truth (evaluator only, never for adapters/verifier): `/__testbed/ground-truth`.

## Scenarios (`testbed/faults.py`)

| ID | Faults | What it exercises |
|---|---|---|
| S1 | none | normal path |
| S2 | API returns 503, nothing saved | API→DOM fallback after proven absence |
| S3 | UI labels/buttons/headers renamed | robust role/label locators |
| S4 | API **saves then** returns 503; UI renamed | partial side effect: must reconcile before DOM fallback |
| S5 | API down + modal overlay on UI pages | overlay handling |
| S6 | API down + silent save failure (UI says saved, stores nothing) | verifier must not pass |
| S7 | API saves then returns 504 | timeout-after-save; same key never duplicates |
| S8 | API down + UI saves then returns 502 | simulated browser/page crash after submit |

The seed only changes generated data (assignment courses, titles, deadlines); fault flags are
fixed per scenario, so `(seed, scenario)` fully reproduces a trial.

## Idempotency model

- **REST**: a second `POST` with the same `idempotency_key` returns `409` + the existing id
  (mirrors Google Calendar's client-supplied event id).
- **UI**: no protection, like a real form. The key can only ride in the notes as
  `ap-key:<key>`, so two submits create two events. This is why every DOM write must be
  reconciled by read-back first.

## Simulation limits (honest)

- Timeouts are simulated as HTTP 504 responses after save, not real socket timeouts.
- "Browser crash" (S8) is simulated server-side as an empty 502 after save; a real Playwright
  crash is injected by the DOM adapter harness in Stage 4.
- The overlay is dismissible with a "Dismiss" button via inline JS.
