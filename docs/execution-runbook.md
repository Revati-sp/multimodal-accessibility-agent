# Execution, verification and recovery runbook (Execution and Verification Layer)

**Status:** mock testbed + real-browser (Playwright) route are implemented and tested offline.
A Google Calendar **test-account** adapter is tested against an offline fake in the default suite.
The opt-in live tests have been run against the dedicated test calendar (2 passed in 9.47s, 0 events
left after cleanup; see the repository README and [google-calendar-setup.md](google-calendar-setup.md)).
No real GUI-model execution exists.

Status log and handoffs to other layers: [execution-status.md](execution-status.md).

## Modules

| Path | Purpose |
|---|---|
| `services/execution/adapters/base.py` | `ActionAdapter` (can_handle / execute / read_back / compensate), `ErrorCategory`, `ReadBack` |
| `services/execution/approvals.py` | Deterministic T0–T3 gate; `ApprovalChecker` interface; in-memory ledger (dev only) |
| `services/execution/write_journal.py` | `WriteIntentJournal` interface; in-memory journal (not durable) |
| `services/verifier/calendar_verifier.py` | Independent read-back verifier (`verify(execution, expected)`) |
| `services/recovery/policy.py` | `recovery_decision()` (unchanged from starter) |
| `services/recovery/reconcile.py` | Resend / route switch only if proven ABSENT |
| `services/recovery/compensate.py` | Explicit scoped undo (create → delete own event; update → restore before-state) |
| `services/verifier/readers.py` | Read paths: mock REST, mock UI HTML (no browser), `CompositeReader` |
| `services/execution/adapters/mock_calendar_api.py` | API route for the mock calendar (create/update/read + compensate) |
| `services/execution/adapters/mock_portal_api.py` | API route for reading a deadline (T0); refuses to guess if ambiguous |
| `services/execution/router.py` | `ExecutionRouter`: authorize → journal → dispatch once → reconcile → maybe switch route |
| `services/execution/service.py` | `ExecutionService`: entry point for the orchestrator; runs one step, handles `verify_calendar_event`, emits events ([execution-service.md](execution-service.md)) |
| `services/execution/events.py` | `TaskEvent` mapping, `EventSink` interface, in-memory sink |
| `services/execution/factory.py` | Builds the service from the Planning and Orchestration Layer's journal/ledger, the Gateway and Platform Layer's event sink and the adapters (`build_service_from_env`) |
| `services/execution/locks.py` | Per-key lock for the whole step: in-process, or PostgreSQL advisory lock across processes |
| `testbed/form_post_adapter.py` | **Simulated** DOM route (HTTP form post, no browser); kept for fast offline tests |
| `services/execution/adapters/dom_playwright.py` | Real-browser DOM route (Playwright/Chromium) for the mock calendar + portal, and a browser reader |
| `services/execution/adapters/gui_mock.py` | MOCK GUI route for the B3 baseline (invented miss rate) |
| `services/execution/adapters/google_calendar.py` | Google Calendar v3 adapter + reader for a dedicated test calendar; `auth`/`check` CLI |
| `testbed/` | Mock portal + calendar REST/UI, scenarios S1–S8 (see `testbed/README.md`) |

## Router decisions (`RoutedExecution.decision`)

| Decision | Meaning | Suggested step status (advisory for orchestrator) |
|---|---|---|
| `VERIFIED` | read-back found exactly one matching record | VERIFIED |
| `ESCALATED` | outcome unknown; nothing resent, no route switch | UNCERTAIN |
| `ROUTES_EXHAUSTED` | every route tried; read-back proves nothing written | FAILED |
| `NOT_AUTHORIZED` / `IDEMPOTENCY_CONFLICT` / `INVALID_REQUEST` | refused before any write | BLOCKED |
| `READ_OK` / `READ_FAILED` | T0 read result | VERIFIED / FAILED |
| `UNVERIFIED_BASELINE` | B4 research baseline only (`verify_writes=False`) | UNCERTAIN |

Re-running the same request (same idempotency key) after a timeout, restart or escalation
reconciles first and does not resend if the write is already there. Re-running a write that was
compensated (undone) is refused as `IDEMPOTENCY_CONFLICT`; it is never silently recreated.

**Same-route resend** (`max_same_route_resends`, default 1): only when the outcome was UNCERTAIN,
read-back proved the write ABSENT, and the adapter is natively idempotent (`native_idempotency`:
mock REST and Google, where a late original and a resend share one id and the second gets 409).
Web-form routes never get a same-route resend. This did not change any Stage 5 trial outcome
(checked: all 400 rows identical).

## Google Calendar adapter (Stage 6)

- Event id = deterministic base32hex hash of the idempotency key, so Google itself rejects a
  duplicate (409 → treated as replay). The key is also stored in `extendedProperties.private`
  for independent lookup by `GoogleCalendarReader`.
- Guards: explicit calendar id, `primary` refused, calendar name must contain "AccessPilot Test",
  OAuth files must live outside the repo, token written `0600`, client-library retries off.
- Errors: 401/403 → NOT_AUTHORIZED, 429/503 → UNAVAILABLE, 408/504/socket timeout → TIMEOUT,
  other 5xx → INTERNAL (UNCERTAIN). All are reconciled by read-back before any resend.
- Deleted event ids stay reserved by Google: re-running a compensated create fails as REJECTED
  rather than silently recreating.
- Offline tests: `tests/execution/test_google_calendar.py` (21, fake API in
  `tests/execution/fake_google_calendar.py`). Live: `tests/live/` (opt-in, skipped by default).
- Gateway flow: with `ACCESSPILOT_LIVE_GOOGLE=1` the factory adds the `google_calendar` router
  (shared write journal and approval ledger) with `allow_t1_writes=False`, so every Google write
  needs a bound approval. The gateway then plans every calendar step on `google_calendar`;
  the deadline is still read from the mock student portal. Offline proof:
  `tests/platform/test_gateway_google_calendar.py`; live: `tests/live/test_gateway_google_live.py`.

## Scenario results (offline tests, `tests/execution/test_router.py`)

| Scenario | Verifying router | B4 (no verification) |
|---|---|---|
| S1 | VERIFIED, 1 event | – |
| S2 | API proven absent → DOM → VERIFIED, 1 event | – |
| S4 | API "failed" but read-back via UI finds it → VERIFIED, **1 event, DOM never sent** | **2 events (duplicate)** |
| S4, no UI reader | ESCALATED, no resend, 1 event | – |
| S6 | ROUTES_EXHAUSTED, never reported done, 0 events | **false done**, 0 events |
| S7 | VERIFIED, 1 event; rerun dispatches nothing | **2 events (duplicate)** |
| S8 | DOM crash → read-back → VERIFIED, 1 event | – |

These are single deterministic test cases. The measured B1–B5 evaluation (400 trials, real
browser DOM route) is in [testbed-results.md](testbed-results.md); harness: `testbed/evaluate.py`.

## Browser route (Stage 4, Playwright)

Setup (optional extras; core tests do not need them):

```bash
pip install -r requirements-execution.txt
python -m playwright install chromium      # ~100 MB, into ~/Library/Caches/ms-playwright
PYTHONPATH=. pytest -q tests/browser       # starts a live testbed on 127.0.0.1 + headless Chromium
```

Without Playwright/Chromium the browser tests are **skipped with the reason printed** (`-rs`).

Behaviour:

- Fields and buttons are found only by accessible label / role / name, from an ordered list of known
  variants (`CalendarUiVocabulary`, `PortalUiVocabulary`). None found exactly once → `LOCATOR_MISSING`, nothing submitted.
- Each filled field is read back before submit; if the browser did not accept the value (e.g. an
  impossible date) the action fails with nothing sent.
- A blocking dialog is closed only via a dismiss-type button (never "Accept"); otherwise `OVERLAY_BLOCKING`.
- Failure before the Save click → `FAILED` (nothing sent). Failure from the click on (error page,
  page crash, timeout) → `UNCERTAIN`, which forces reconciliation.
- Every action uses a fresh browser context (no cookies shared). Evidence holds the URL path, the
  status message and which label variants matched; no page text, titles or screenshots.

Browser test results (`tests/browser`, real Chromium vs live mock testbed): S1 create; S3 renamed
labels handled and unknown labels fail without submitting; S5 overlay dismissed, or blocked before
submit; S6 adapter believes success and the router never reports done; S8 and a real page crash
after submit are UNCERTAIN and reconciled to exactly one event; S2/S4 router fallback and
reconciliation use the browser reader; portal deadline read under S1/S3/S5.

## Known limits

- The browser adapters target the mock testbed's markup; a real calendar UI needs its own vocabulary
  and reader (the browser reader relies on the testbed's `data-event-id` list items).
- A "crash" is simulated by closing the page after the server answered, or by S8's 502 page; real
  process crashes were not tested.
- The fast offline tests still use the simulated form-post DOM route.
- The UI reader parses the mock calendar's own HTML (`data-event-id`); a real UI needs its own reader.
- `CompositeReader` trusts ABSENT from a reader marked `authoritative_for_absence`. That holds for the
  testbed's shared state; a real eventually-consistent calendar may need a delay/second read.
- Update verification compares only the changed fields; an update that hits a timeout and is found
  unapplied is escalated (conservative), not re-sent.

## Safety rules implemented

1. **Authorization** (`authorize`): T0 allowed; T1 allowed only when `ExecutionPolicy.allow_t1_writes`;
   T2 needs an unexpired grant bound to task, step, plan version, action and an argument digest,
   usable for one idempotency key only (no replay); T3 is never automated.
   `ExecutionRequest.approved=True` alone never authorizes. A planner cannot down-tier a write
   (effective tier = max(declared, action minimum)).
2. **Journal before write**: `record_intent` stores key + arguments first; reusing a key for a
   different write raises `IdempotencyConflict`.
3. **Adapter outcome ≠ completion**: failures with unknown effect (timeout, crash, internal) are
   `UNCERTAIN`; even `FAILED` must be reconciled because services can error after a partial save (S4).
4. **Verification** reads the authoritative calendar by idempotency key / external id and compares
   title, date, start time and ids. Mismatch, duplicates, id mismatch or an unreachable source give
   `UNKNOWN` (never `ABSENT`) so they cannot trigger a resend.
5. **Reconciliation**: VERIFIED → continue; ABSENT → resend with the same key or switch route;
   UNKNOWN → escalate, no resend, no route switch.

## Interfaces needed from other layers

- **Planning and Orchestration Layer (orchestrator):** a durable `WriteIntentJournal` (PostgreSQL) and an `ApprovalChecker`
  backed by the real approval ledger. Until then, in-memory versions are used in tests only.
- **Orchestrator** decides task status; this layer never sets a task `COMPLETED`.

## Proposed contract amendments (not applied; need review by every layer)

1. `ExecutionRequest.approved: bool` cannot carry a bound approval. Proposal: add
   `approval_id: str | None` so the executor can look up the exact grant.
2. The action allowlist has no `delete_calendar_event`; compensation therefore stays internal to
   recovery and is not a plannable step.
3. `TaskEvent.kind` has no failed/blocked kind; the service uses `step.executed` (FAILED) and
   `task.updated` (BLOCKED) with `payload.step_status`. Proposal: add `step.failed` and `step.blocked`.

## Tests

```bash
PYTHONPATH=. pytest -q tests/execution tests/verifier tests/testbed
```
