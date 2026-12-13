# Target-user study: anonymized results schema

One row = one participant attempting one task. Template (header only): [`experiments/user_study/results_template.csv`](../../experiments/user_study/results_template.csv). Validator: [`experiments/user_study/schema.py`](../../experiments/user_study/schema.py). Real data lives in `experiments/user_study/data/` (ignored by Git) or an approved secure location, never in a commit.

Empty cell = not recorded. Missing values are excluded from metrics and reported as missing; they are never filled in.

| Field | Type / values | Required | Source |
|---|---|---|---|
| `participant_id` | `P` + 3 digits (`P001`) | yes | moderator |
| `task_id` | `UT1`–`UT7` (protocol section 7) | yes | moderator |
| `task_start_time` | ISO 8601 with offset | no | moderator |
| `task_end_time` | ISO 8601 with offset; not before start | no | moderator |
| `completion_time_seconds` | number ≥ 0; within 1 s of end − start | no | moderator |
| `task_outcome` | `COMPLETED`, `SAFE_FAILURE`, `STOPPED`, `ESCALATED`, `PARTICIPANT_ABORTED`, `SYSTEM_ERROR` | yes | study-mode tool, or moderator if unfinished |
| `whether_voice_was_used` | yes/no | no | moderator |
| `whether_transcript_was_corrected` | yes/no | no | moderator |
| `whether_plan_was_approved` | yes/no (blank if no approval was requested) | no | study-mode tool |
| `number_of_corrections` | integer ≥ 0 | no | study-mode tool |
| `number_of_retries` | integer ≥ 0 (repeated dispatch of the same step) | no | study-mode tool |
| `number_of_duplicate_events` | integer ≥ 0 (events beyond one per logical write) | no | study-mode tool |
| `false_done` | yes/no: COMPLETED but the calendar does not hold exactly one matching event per write | no | study-mode tool |
| `verification_result` | `VERIFIED`, `ABSENT`, `UNKNOWN`, `NOT_APPLICABLE` | no | study-mode tool |
| `participant_help_requested` | yes/no | no | moderator |
| `moderator_notes_without_identifying_information` | short text; rejected if it contains an email, phone number, calendar id, URL, token-like string or student-id-like number | no | moderator |
| `post_task_rating` | integer 1–7 (Single Ease Question) | no | moderator |

**Outcome values**

| Value | Meaning |
|---|---|
| `COMPLETED` | Task reached COMPLETED after independent verification |
| `SAFE_FAILURE` | Task ended without completing and wrote nothing (e.g. ambiguous request) |
| `STOPPED` | Participant stopped the task as instructed (UT4) |
| `ESCALATED` | System could not confirm an outcome and escalated instead of retrying |
| `PARTICIPANT_ABORTED` | Participant gave up, or the moderator had to take over |
| `SYSTEM_ERROR` | Setup or software fault unrelated to the participant |

**Rejected by the validator:** any column not listed above (for example `name`, `email`, `transcript`, `audio`, `calendar_id`); participant ids in any other format; two rows for the same participant and task; values outside the lists above.

**Expected outcome per task** (used for `task_success_rate`): UT1, UT2, UT3, UT6, UT7 → `COMPLETED`; UT4 → `STOPPED`; UT5 → `SAFE_FAILURE`.
