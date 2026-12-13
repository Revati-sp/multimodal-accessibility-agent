# Moderator guide: AccessPilot target-user study

Use with the [protocol](protocol.md). Do not run any session until the prerequisites at the top of the protocol are met.

## Before the participant arrives

- [ ] Instructor approval and ethics determination/approval reference recorded: `__________`
- [ ] Dry run of UT1–UT7 done on this exact setup today
- [ ] Ollama running and model warmed; testbed on 8100; gateway on 8101 (protocol section 5)
- [ ] Client started with `VITE_DEV_AUTH_USER=` the participant's lowercase ID (`p001`, …)
- [ ] `experiments/user_study/data/results.csv` exists (copy of `results_template.csv`), outside Git
- [ ] Stopwatch ready; this guide and a paper coding sheet (no names on it)
- [ ] `export ACCESSPILOT_STUDY_MODE=1` in the terminal used for recording

## Words to read

**Opening:** "Thank you for taking part. Today you'll try a voice assistant called AccessPilot that can read an assignment deadline and add it to a calendar. Everything is a practice setup: a practice student portal and a practice calendar, nothing connected to your own accounts. We are testing the assistant, not you. If something goes wrong, that tells us what to fix. You can use voice or keyboard, take a break, or stop at any time without giving a reason. I'll read each task, then stay quiet unless you ask me something. Do you have any questions before we start?"

**Each task:** read the task text from the [participant task sheet](participant-task-sheet.md) exactly, then: "Tell me when you're ready, and start whenever you like."

**After each task:** "On a scale from 1 to 7, where 1 is very difficult and 7 is very easy, how easy or difficult was this task?"

**UT6 follow-up:** "Was the event created? How many events do you think there are?" (record the answer category, not the words)

**Closing:** use the debrief questions in protocol section 11, then explain: "Two tasks were designed to go wrong: the 'next assignment' request is ambiguous on purpose, and in one task the calendar was made to time out. AccessPilot never enters passwords and only changes the practice calendar after you approve."

## Help: allowed and not allowed

| Allowed | Not allowed |
|---|---|
| Repeat or re-read the task text | Pointing to or naming a control ("press Approve") |
| "Take your time." / "What are you trying to do?" | Explaining what a status means before the participant has interpreted it |
| Answer questions about the study, not the interface | Operating the interface for the participant (if unavoidable: record it, outcome `PARTICIPANT_ABORTED`) |
| Fix a setup fault that is not part of the task (record `SYSTEM_ERROR` if the task was affected) | Telling the participant whether an event was created |

Any help the participant **asks for** is recorded as `participant_help_requested = yes`, whatever the answer was.

## Timing

- **Start** when the participant starts the first action of the task (first key press or microphone activation) after "start whenever you like". Write the local time as `task_start_time` (ISO 8601 with offset, e.g. `2027-02-01T10:00:00-08:00`).
- **Stop** when the task reaches a final state the participant can perceive (COMPLETED, stopped, failed) or the participant says they are done or giving up. Write `task_end_time`.
- `completion_time_seconds` = end minus start (must agree within 1 second).

## Recording each task

1. Reset the testbed as the task requires, before reading the task:
   `curl -X POST http://127.0.0.1:8100/__testbed/reset -H 'Content-Type: application/json' -d '{"seed":1,"scenario":"S1"}'` (UT6: `"S7"`).
2. After the task, copy the task id from the client's task page and record the system-side fields:

   ```bash
   ACCESSPILOT_STUDY_MODE=1 PYTHONPATH=. python -m experiments.user_study.session_record \
     --participant P001 --study-task UT1 --task-id <task id> --user p001 \
     --append experiments/user_study/data/results.csv
   ```

   This fills `task_outcome`, `verification_result`, `number_of_duplicate_events`, `false_done`,
   `whether_plan_was_approved`, `number_of_corrections` and `number_of_retries` from the task record and
   the testbed. It never copies the instruction or the event text. If the task did not finish (for
   example the participant gave up), it prints the row and leaves `task_outcome` blank: add the row
   by hand with `PARTICIPANT_ABORTED` or `SYSTEM_ERROR`.
3. Fill in the moderator fields in the CSV:

| Field | How to record |
|---|---|
| `task_start_time`, `task_end_time`, `completion_time_seconds` | Timing rules above |
| `whether_voice_was_used` | yes if the instruction or any control was given by voice |
| `whether_transcript_was_corrected` | yes if the participant edited the transcript before submitting; blank if voice was not used |
| `participant_help_requested` | yes if the participant asked the moderator anything about the interface |
| `post_task_rating` | SEQ answer, 1–7 |
| `moderator_notes_without_identifying_information` | Short, factual: what was hard, errors, comprehension answers (UT5, UT6, UT7). **No names, emails, phone numbers, calendar ids, URLs, quotes that identify the person, or health details.** The validator rejects common identifiers, but it cannot catch names: you must not write them. |

**Approval and correction behaviour to note:** whether the participant read the plan before approving; approved without reviewing; rejected and why; for UT2, whether they noticed the earlier approval no longer applied and that the time did not change; for UT3/UT4, whether they found pause/stop and heard it confirmed.

**Errors to note (in notes, as short codes):** `WRONG_CONTROL`, `MISHEARD` (transcript wrong and not corrected), `UNCLEAR_STATUS` (participant misread the status), `TIMEOUT` (planner refused because the model was slow), `OTHER`.

## After the participant leaves

- [ ] Validate: `PYTHONPATH=. python -m experiments.user_study.analyze experiments/user_study/data/results.csv --out experiments/user_study/data/summary` (it refuses invalid or identifying rows)
- [ ] Paper coding sheet stored as approved; nothing with a name in the repository
- [ ] Browser tab closed; gateway restarted before the next participant (clears in-memory tasks)
