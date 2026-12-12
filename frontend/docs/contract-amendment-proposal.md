# Proposed contract amendments (frontend) — NOT APPLIED

**Status:** proposal for Shared Contracts review by every layer. `shared/schemas.py`, `docs/api-contracts.md` and `docs/event-contracts.md` were **not modified**. The frontend works with schema `1.0.0` as frozen. Each gap below currently falls back to “not reported”.

**Proposed by:** Accessible Client Layer · **Affects:** Gateway and Platform Layer, Planning and Orchestration Layer, Execution and Verification Layer

## A1. Typed `TaskEvent.payload` per kind (non-breaking, additive)

Today `payload` is `dict[str, Any]`, and only the `step.uncertain` example is documented. The frontend needs these keys to show the route, the difference between execution and verification, the evidence, and which step needs approval. It already reads them when present.

| kind | Proposed payload keys |
|---|---|
| `task.created`, `task.updated`, `task.completed` | `status: TaskStatus`; optional `step_id`, `verification: VerificationResult.status` |
| `step.ready` | `step_id` |
| `step.executed` | `step_id`, `route: API\|DOM\|GUI`, `outcome: SUCCESS\|FAILED\|UNCERTAIN` (no `external_id` or secrets) |
| `step.verified` | `step_id`, `status: VERIFIED`, `evidence: {…}` (redacted, human-readable) |
| `step.uncertain` | `step_id`, `route`, `reason` (as already documented) |
| `approval.requested` | `step_id`, `risk_tier`, optional `expires_at` (ISO-8601) |
| `task.interrupted` | `action: InterruptKind`, `status: TaskStatus` |

## A2. Approval expiry and response shape

- Add an optional `expires_at` to the approval request (event payload or a future `ApprovalPrompt` model). `docs/state-and-safety.md` already requires approvals to bind an expiration.
- Define the `POST /confirmations/{step_id}` success response. `feat/yukta-platform` now returns the TaskView, while the frozen doc still says “reserved”. The doc should say it records the decision and does not mean the action executed. The frontend treats any 2xx as “sent” and re-reads the task.

## A3. Journal entry minimum fields

`TaskView.journal` is `list[dict]`. The proposed minimum per entry is `created_at`, `kind`, `plan_version`, optional `step_id`, `message` (human-readable, no secrets), and optional `route`/`outcome`/`evidence`/`verification`/`reason`. Today the gateway's entries have no timestamp, and the UI shows “Time not recorded”.

## A4. `/ws/session` subscription protocol — implemented in the gateway, needs documenting

`feat/yukta-platform` implements `{"type":"auth","token"}` followed by `{"type":"subscribe","task_id","after_event_id"?}`, replays history on subscribe, sends only TaskEvent frames, and uses close codes 4400/4401/4404/4429/4503. The frontend now speaks this protocol. Proposal: add this to `docs/event-contracts.md` or `docs/api-contracts.md` in a reviewed PR, so it becomes part of the frozen contract instead of living only in code.

## A5. Gateway CORS (platform)

Allow the frontend origin, or serve the built frontend from the gateway origin. Today development uses the Vite proxy.

## A6. Optional: list tasks

`GET /api/v1/tasks?limit=…` would let History show earlier sessions. Without it, History is limited to the current browser tab.

## A7. Explicit human-takeover signal (non-breaking)

The frontend detects takeover from `risk_tier: "T3"` on the current step of a paused task (frozen fields only). Proposal: when the orchestrator pauses for direct human control, include `reason: "human_takeover_required"` and `step_id` in the `task.updated` payload. The frontend already reads and announces that reason when present.

## Safety observation (no contract change; for the Planning and Orchestration Layer)

`services/orchestrator/core.py` handles `CORRECT` by resetting every step that is not `VERIFIED` to `PENDING`, **including `UNCERTAIN` steps**. If a write is uncertain, a correction followed by resume could run it again. That conflicts with `docs/state-and-safety.md` (“reconcile existing side effects before re-execution”). The frontend demo backend keeps `UNCERTAIN` steps as they are. We suggest the orchestrator do the same, or refuse correction until reconciliation.
