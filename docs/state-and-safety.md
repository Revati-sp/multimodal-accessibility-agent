# State, safety and recovery rules

## State transitions (recommended implementation; starter only covers a subset)

`CREATED → PLANNING → READY → EXECUTING → VERIFYING → COMPLETED`. The executor may enter `AWAITING_APPROVAL`, `PAUSED`, `RECOVERING`, `ESCALATED` or `FAILED` as appropriate. `CANCELLED` and `COMPLETED` are terminal for the task. In-flight writes can finish after pause: record and reconcile them before resuming. Step states: `PENDING`, `RUNNING`, `VERIFIED`, `FAILED`, `UNCERTAIN`, `INVALIDATED`, `BLOCKED`.

## Risks and approvals

- **T0** read-only: proceed in authorized scope.
- **T1** reversible write (e.g. dedicated test-calendar event): may be allowed by explicit project policy; journal before execution.
- **T2** consequential actions such as sending a message or submitting a form: explicit scoped approval required.
- **T3** credentials, CAPTCHA, payment, high-impact actions: pause for direct human control; no automated bypass.

Approval must bind authenticated user, task ID, step ID, plan version, exact action arguments, and expiration. The frontend cannot authorize by merely supplying `approved:true`. The sample test mock is not a production approval service.

## Uncertain write protocol

1. Persist intent, stable idempotency key and expected outcome **before** external write.
2. Execute once. If timeout/error, classify external result `UNCERTAIN` rather than `FAILED`.
3. Independently read authoritative external state, using external ID or idempotency metadata if supported.
4. If found and matches: `VERIFIED`, proceed. If proven absent: safe retry/replan with same logical identity. If unknown: `ESCALATED`, stop and explain uncertainty.
5. Never switch API to DOM for a write while the original write may already have succeeded.
6. Compensation is domain-specific; an undo request must not be falsely reported as rollback guarantee.

## Corrections

Generate plan version n+1; compute changed constraints; preserve unaffected `VERIFIED` steps; invalidate affected downstream steps; reconcile existing side effects before re-execution. Do not run the old and new plan concurrently.

## Current implementation (gateway flow)

The sections above are the design rules. This section records what the current code does; diagrams are in [`detailed_architecture.md`](detailed_architecture.md).

**Task states actually entered.** `CREATED` (plan validated and stored) → `EXECUTING` (read steps) → `AWAITING_APPROVAL` (before a calendar write) → `READY` (briefly, after a valid approval) → `EXECUTING` (the write, then a separate verify step) → `COMPLETED`. Other exits: `ESCALATED` (outcome cannot be confirmed), `FAILED` (for example an ambiguous deadline read, with nothing written), `PAUSED` (pause, correction or rejected approval) and `CANCELLED` (stop). `PLANNING`, `VERIFYING` and `RECOVERING` are defined in the schema, but the current backend does not stop in them: verification runs as its own step while the task is `EXECUTING`. `COMPLETED` is set only when every active step is `VERIFIED`.

**Dispatch.** The gateway asks the orchestrator to dispatch only when `AUTO_DISPATCH=1` and an execution service is configured, after task creation, a valid approval, `RESUME` and `CORRECT`. Each dispatch runs only steps whose dependencies are verified on the current plan version.

**Approvals.** The safety gate does not authorize writes on its own. T0 read steps run without approval. A calendar write runs only with a valid approval bound to user, task, step, plan version, action, arguments and expiry (`APPROVAL_TTL_S`, default 600 s): always for the Google Calendar test calendar, and for the mock calendar when `ACCESSPILOT_ALLOW_T1_WRITES=0`. The execution service checks its own grant again before writing. A plan cannot mark a write below T1.

**Recovery and reconciliation.** Before any resend, the execution router reads the external system again. If the event is found and matches, the step is `VERIFIED`. If the read proves nothing was written, it may resend once with the **same** idempotency key (or switch route); a write is never retried blindly. If the outcome cannot be confirmed, the step is `UNCERTAIN`, the task becomes `ESCALATED`, and the user is told. Re-dispatching a task reuses the write journal, so it reconciles instead of writing a duplicate.

**Corrections through the gateway.** A correction creates plan version n+1, keeps unaffected `VERIFIED` steps, invalidates the earlier approval and leaves the task `PAUSED` until `RESUME`, after which the write needs a new approval. The gateway does not pass a clock, so a corrected date or time in the wording is not applied to the event; the event time comes from the assignment deadline read from the mock student portal.
