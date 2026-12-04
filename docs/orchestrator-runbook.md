# Orchestrator runbook

These are the task and step transitions implemented in `services/orchestrator/`. `MemoryTaskStore` and `PostgresTaskStore` use the same rules. `summarize` reads the stored record and does not ask a model whether the task is done.

`PostgresTaskStore` commits the task status, the current plan, its steps and dependencies, the approval ledger, and the journal in one transaction. A nested pause during dispatch is part of that same transaction. If the executor raises, the transaction rolls back and the last committed task remains. A new store instance sees only committed rows. Prior `plan_version` rows are kept when a correction adds the next version.

The gateway process still constructs `MemoryTaskStore`. The confirmation HTTP route is unchanged.

## Task transitions

`COMPLETED` and `CANCELLED` are terminal. From either status, `PAUSE`, `RESUME`, `STOP`, and `CORRECT` raise `invalid transition` and append nothing. `STATUS` is legal from every status, including the terminal ones, and leaves the status unchanged.

| From | Event | To | Effect |
|---|---|---|---|
| none | `create` | `CREATED` | Store the plan at version 1 and append `task.created`. The durable task row stores the `user_id` passed to `create`. Later saves leave that owner in place. Nothing is executed. A rejected plan is not stored. |
| `CREATED`, `READY`, `EXECUTING`, `AWAITING_APPROVAL` | dispatch sends a step | `EXECUTING` | Append `step.ready` with the idempotency key, then set the step to `RUNNING`, then call the executor or `ExecutionService.execute` once. |
| end of a dispatch that was allowed to run | every non-`INVALIDATED` step is `VERIFIED`, and the task is not `CANCELLED` | `COMPLETED` | Append `task.completed`. |
| any non-terminal status | `PAUSE` | `PAUSED` | Record every `RUNNING` step id. Hand each `RUNNING` write to the reconcile callback. Leave those steps `RUNNING`. |
| `PAUSED` | `RESUME` | `READY` | `RESUME` from any other status raises `invalid transition` and appends nothing. |
| any non-terminal status | `STOP` | `CANCELLED` | Same in-flight handoff as pause. |
| any non-terminal status | `CORRECT` with an instruction | `PAUSED` | Plan version increases by 1. See corrections below. |
| a `PENDING` step needs T2 approval | dispatch | `AWAITING_APPROVAL` | Append `approval.requested` once for that step version. |
| `AWAITING_APPROVAL` | `decide(approved=True)` for that step version | `READY` | Store the approval. Do not execute the step. |
| any non-terminal status | `decide(approved=False)` | `PAUSED` | Set that step to `BLOCKED`. |
| a `PENDING` step is T3, or its stored decision is a rejection | dispatch | `PAUSED` | Set that step to `BLOCKED`. |
| after a step is sent | adapter `UNCERTAIN` with no verifier, verifier `UNKNOWN`, an unreadable result, or the plan version changed during the call | `ESCALATED` | Set that step to `UNCERTAIN`. |
| after a step is sent | adapter `FAILED` with no verifier, or verifier `ABSENT` after the attempt limit | `FAILED` | Set that step to `FAILED`. |
| `PAUSED`, `CANCELLED`, `COMPLETED`, `FAILED`, `ESCALATED`, `RECOVERING` | dispatch | unchanged | The executor is not called. |

Dispatch of a task that still has eligible work, with nothing `RUNNING` and no hold status above, ends at `READY`.

`FAILED` and `ESCALATED` are not terminal for interrupt. Pause, stop, and correct are still accepted from those statuses. `PLANNING` and `VERIFYING` are schema values. This orchestrator does not assign them.

## Step transitions

A step is eligible when its status is `PENDING`, its `plan_version` equals the task plan version, and every dependency is `VERIFIED` on that same plan version.

| From | Event | To |
|---|---|---|
| `PENDING` | dispatch journals `step.ready` and calls the executor | `RUNNING` |
| `RUNNING` | verifier returns `VERIFIED` | `VERIFIED` |
| `RUNNING` | adapter `SUCCESS` and no verifier was given | `RUNNING` |
| `RUNNING` | adapter `UNCERTAIN` and no verifier was given, or verification is `UNKNOWN` or unreadable | `UNCERTAIN` |
| `RUNNING` | adapter `FAILED` and no verifier was given | `FAILED` |
| `RUNNING` | verifier returns `ABSENT` and attempts remain | `PENDING` |
| `RUNNING` | verifier returns `ABSENT` at the attempt limit | `FAILED` |
| `PENDING` or `BLOCKED` | `decide(approved=True)` | `PENDING` |
| `PENDING` | `decide(approved=False)`, a stored rejection, or T3 | `BLOCKED` |
| `VERIFIED` | correction whose new schedule does not change it | `VERIFIED` |
| `RUNNING` | correction that does not invalidate it | `RUNNING` |
| any | correction that selects the step or a descendant of a selected write | `INVALIDATED` |

`INVALIDATED` steps are ignored when deciding whether the task is complete. `RUNNING` is not `VERIFIED`, so a dependent step stays ineligible.

## Dispatch rules

A step is sent only when all of the following hold:

- The task status is outside `PAUSED`, `CANCELLED`, `COMPLETED`, `FAILED`, `ESCALATED`, and `RECOVERING`.
- The caller passes the current plan version, when it passes one. A mismatch raises `stale plan version` before any executor call and before any journal append.
- The step is eligible, as defined above.
- The risk tier allows it.

Risk tiers:

- **T0.** Send. `ExecutionRequest.approved` stays false.
- **T1.** Send only when the caller passes `allow_reversible_writes=True`. Otherwise the step stays `PENDING` and the report skip reason is `policy`.
- **T2.** Send only with a matching approval. Otherwise set `AWAITING_APPROVAL` and skip reason `approval`. `ExecutionRequest.approved` is true only for that match.
- **T3.** Do not send. Set the step to `BLOCKED`, the task to `PAUSED`, and journal `reason=human_control`. A stored approval does not bypass this.

The idempotency key is the hash of the task id, step id, plan version, action, and canonical arguments. `step.ready` is appended with that key before the executor is called. The same logical step, including an `ABSENT` retry, reuses the key. The attempt limit is three calls (`MAX_RETRIES + 1`). One dispatch does not retry a step it already issued.

When dispatch is given an `ExecutionService`, each eligible step is sent with one `execute` call. The step status and the next action come from that result. A verified `read_deadline` copies `evidence.assignment` onto each pending calendar write that depends on it: title (course plus title when both are present), `date` from `due_date`, and `start_time` from `due_time`. The verify step is then given that write's new idempotency key. A verified read with no usable title and due date sets `ESCALATED` and does not send the write. `CONTINUE` allows a later eligible step in the same dispatch. `ESCALATE_TO_HUMAN` sets `ESCALATED`. `RETRY_OR_REPLAN` and `REPLAN` set `FAILED`. `REQUEST_APPROVAL` sets `AWAITING_APPROVAL`. `HUMAN_TAKEOVER` and `FIX_REQUEST` set `PAUSED`. The service does not mark the task `COMPLETED`. `_refresh_status` does that only when every step that is not `INVALIDATED` is `VERIFIED`.

Pause during the executor call stops later steps in that dispatch. The step already sent stays in flight. Its `RUNNING` id is on the pause journal entry as `reconcile_step_ids`. Write actions among those steps are passed to the reconcile callback. The orchestrator does not mark them verified or failed because they were paused.

## Failure rules

- Adapter `SUCCESS` is not verification. With no verifier, the step stays `RUNNING` and dependents stay ineligible.
- Adapter `UNCERTAIN` with no verifier sets the step to `UNCERTAIN` and the task to `ESCALATED`. A later dispatch does not send it.
- Verifier `UNKNOWN`, an unreadable executor result, or a plan version that changed while the executor was running also sets `UNCERTAIN` and `ESCALATED`. Dispatch does not send the step again.
- Verifier `VERIFIED` after an adapter `UNCERTAIN` result marks the step `VERIFIED`. The independent read is the evidence.
- Verifier `ABSENT` returns the step to `PENDING` for a later dispatch with the same idempotency key, until the third attempt, which sets `FAILED`.
- `ESCALATED` and `FAILED` are hold statuses. Dispatch does not leave them for `COMPLETED`.
- An instruction that names two deadline sources, such as canvas and the student portal, does not produce a plan. One named source is stored on the read step as `student_portal`.
- `summarize` says the task is done only when the status is `COMPLETED` and at least one step is `VERIFIED`. An escalated task is reported as not done.
- `CANCELLED` stays `CANCELLED` even if every step is `VERIFIED`.

## Approvals

`decide` stores a decision and does not execute the step. `interrupt` accepts `PAUSE`, `RESUME`, `STOP`, `STATUS`, and `CORRECT`. Spoken `APPROVE` and `REJECT` go through `apply_text` to `decide` for the step currently awaiting approval. The authenticated `user_id` is the argument supplied by the caller.

A decision is stored only when the user id is non-empty, `expires_at` is timezone-aware and later than the reference clock, the task is non-terminal, and the step is `PENDING` or `BLOCKED` on that plan version. The stored record binds user id, task id, step id, plan version, action, canonical arguments, and expiry.

Dispatch treats an approval as a match only when every one of those fields matches the step and `expires_at` is still later than the reference clock. A different user, a changed argument, an expired time, or a new plan version does not match. The old row can remain in the ledger. It does not authorize the new version.

A rejection sets the step to `BLOCKED` and the task to `PAUSED`.

## Corrections

`CORRECT` requires an instruction. The task ends `PAUSED` at plan version n+1.

A date is taken from the instruction only when the caller supplies both a reference clock and a timezone. An impossible date raises `invalid transition` before the plan or the journal changes. With no clock or no timezone, the correction does not invent a date. `VERIFIED` steps stay `VERIFIED`. `RUNNING` steps stay `RUNNING`. Other steps return to `PENDING`.

When the clock and timezone resolve a new schedule, write steps whose arguments differ, and their descendants, become `INVALIDATED`. The new schedule is written onto those invalidated write steps. `VERIFIED` writes in that set are passed to reconcile at the old plan version before the plan is replaced. `RUNNING` writes are passed to reconcile as well. A `RUNNING` step that is not in the invalidated set stays `RUNNING`, so dispatch does not send it a second time. A `BLOCKED` step stays `BLOCKED` when a resolved schedule does not select it. A correction that does not resolve a schedule returns a `BLOCKED` step to `PENDING`.

Each invalidated step also gets a pending successor, `{step_id}-v{plan_version}`. The successor keeps the corrected arguments. A dependency on an invalidated step points at that step's successor. Resume, then dispatch, runs those successors. The task is not `COMPLETED` while a successor is still pending. Invalidated steps alone do not count as finished work.

A resolved clock time is stored as both `time` and `start_time` (`HH:MM`). The calendar adapter reads `start_time`.

The old and new plans are not executed together. Resume, then dispatch, runs eligible steps on the new version only.

### Correction comparison (mock calendar, 2026-11-17 15:00 America/Los_Angeles)

The instruction is "Remind me 30 minutes before Thursday at 4 pm". The correction is "Remind me Friday at 5 pm" (`2026-11-20` `17:00`). Time is a fixed cost per action, not a wall clock. Selective replanning is the orchestrator. Naive restart throws away the plan and runs it again, and does not undo the old event.

| Trace | Policy | After the correction | Repeated actions | Time (ms) | Invalid writes | Live events | Correct final state |
|---|---|---|---|---|---|---|---|
| Write already verified | Selective | undo, then `create-event-v2`, `verify-event-v2` | 0 | 145 | 0 | Fri 17:00 | yes |
| Write already verified | Restart | read, create, and verify again | 2 | 150 | 1 | Thu 16:00 and Fri 17:00 | no |
| Only the read verified | Selective | `create-event-v2`, `verify-event-v2` | 0 | 120 | 0 | Fri 17:00 | yes |
| Only the read verified | Restart | full plan again | 1 | 150 | 0 | Fri 17:00 | yes |

The duplicate is the restart row: the Thursday event is still there when Friday is created. Selective removes a verified write before it issues the successor, so that row has one live event.

## Durable commit

On `PostgresTaskStore`, create, interrupt, dispatch, decide, and apply_text each open one transaction. The commit includes the status and every journal line produced by that call. A dispatch that pauses inside the executor commits the `RUNNING` step, the pause, and `reconcile_step_ids` together.

A failed call commits none of its own journal lines. After an executor exception, a reloaded task still has its previous status, its previous step statuses, and its previous journal.

Reloading a `PAUSED` task whose step is `RUNNING` does not send that step. Dispatch returns without calling the executor.

## Write-intent journal

`PostgresWriteJournal` implements `WriteIntentJournal`. `record_intent` commits status `INTENDED` and its history row before it returns, so a crash after that return still shows the write was intended. `transition` to `DISPATCHED` locks the row. The update from `INTENDED` is allowed once. A second caller that finds the row already `DISPATCHED` raises `dispatch already claimed` and does not append another history row. A later `DISPATCHED` from a non-terminal status such as `ABSENT` is a new attempt and is recorded. `VERIFIED` and `COMPENSATED` stay terminal, except `VERIFIED` may move to `COMPENSATED`. A new journal instance sees only committed rows.

## Approval grants

`PostgresApprovalLedger` implements `ApprovalChecker`. A durable `decide` that approves writes one `ApprovalGrant` in the same transaction as the approval row. A rejection deletes that grant when it has not been consumed. `add` commits one grant bound to the user, task, step, plan version, action, `arguments_digest`, and expiry. `grants_for` returns the grants for that task, step, and plan version, including one that has already been used. `consume` claims the grant for one idempotency key. The same key may consume it again. A different key gets no claim. The claim is one update that matches only an unused grant or a grant already used by that same key. A new ledger instance sees only committed grants and claims. A missing grant id is not consumed.
