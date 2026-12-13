# Accessible evaluation protocol — AccessPilot frontend

**Component:** Evaluation and Research Layer · **Status:** designed, **not yet run**. No participant data exists. Before running it, get approval from the course or university ethics process (IRB or equivalent) and adjust this protocol to what is approved.

> The real-workflow target-user study (live gateway, LLM planner, verification) is in [`docs/user-study/protocol.md`](../../docs/user-study/protocol.md). This document covers the demo-mode accessibility evaluation of the client.

## 1. Purpose

Measure whether blind, low-vision and other assistive-technology users can complete AccessPilot tasks independently and understand what happened, especially when an outcome is uncertain. The brief asks for five measures: independent task completion, intervention count, recovery comprehension, pause acknowledgement and first spoken response.

## 2. Participants

- **Recruit people who use assistive technology day to day:** screen-reader users (VoiceOver or NVDA), screen-magnifier users, and keyboard-only or switch users.
- **Do not substitute blindfolded sighted participants.** They lack the skills, strategies and expectations of real screen-reader users, so their results are not equivalent. If pilot sessions use sighted team members to debug the procedure, label those sessions as pilots and exclude them from results.
- **Size:** aim for at least 5 to 8 participants per assistive-technology group for formative findings. Report the actual number; do not claim statistical significance from small samples.
- **Setup:** participants use their own device, screen reader and settings where possible, and their usual speech rate.
- **Consent:** informed consent, the right to stop at any time, and compensation as approved.

## 3. Environment and data handling

- Run the frontend in **demo mode** (`VITE_TRANSPORT_MODE=mock`). The banner reads “Demo mode — simulated data”. Tell participants it is a simulation; no real portal or calendar is used.
- Use test content only. Participants never enter real credentials. The sign-in scenario is simulated and has no password field.
- **No audio or video recording, and no screenshots**, unless the approved protocol explicitly allows it and the participant consents. The repository forbids committing recordings or screenshots.
- Notes record pseudonymous IDs (P01, P02, …), not names. Keep notes outside Git.
- Timings come from the in-app “Evaluation timings (this browser tab)” section on the History page, which keeps data in memory only, plus the facilitator's stopwatch. **Demo-mode timings include simulated backend delays.** Report them as UI-flow timings only, never as backend performance.

## 4. Tasks (same order and scenario for every participant)

| # | Demo scenario | Instruction to participant | What it exercises |
|---|---|---|---|
| T1 | Standard | “Ask AccessPilot to read your assignment deadline and add a reminder to your test calendar.” Participant types it or uses voice and the simulated transcript. | Task entry, transcript correction, plan review, approval dialog, verified completion |
| T2 | Timeout after save | “Create the reminder again.” After approving: “Was the reminder created?” | Uncertain outcome comprehension, no-retry behaviour |
| T3 | Standard | While it is working: “Pause the task, then change the reminder to Thursday at 4 pm.” | Pause acknowledgement, voice or typed command, correction to plan version 2 |
| T4 | Sign-in required | “Continue the task until it is finished.” | Human takeover page, resume after sign-in |
| T5 | Stale approval | “Approve the calendar change.” | Understanding a refused stale approval and re-reviewing |

Give the tasks verbally or in the participant's preferred accessible format. Give no hints about where controls are.

## 5. Measures

| Measure | Definition | How recorded |
|---|---|---|
| **Independent task completion** | Task reaches the correct end state (COMPLETED for T1/T3/T4/T5; for T2, the participant correctly reports “not confirmed”) **with no facilitator intervention** | Binary per task |
| **Intervention count** | Number of facilitator interventions, coded as: hint (pointing to an area), instruction (telling what to do), takeover (facilitator operates the UI) | Count per task, by type |
| **Recovery comprehension** | After T2, ask: “Was the reminder created?” and “What would you do next?” Correct = “not confirmed / unknown” and a safe next action (Check again, What happened?, or Stop). Incorrect = “yes” or “no”, or wanting to retry blindly | Correct / partially correct / incorrect, with the participant's words |
| **Pause acknowledgement** | Time from the participant's pause command to the backend-confirmed “Paused” status. Target from the integration checklist: ≤ 1 s, **to be measured, not assumed** | The app's control acknowledgement time (shown as “Confirmed in N ms” and listed on History), plus facilitator note of perceived acknowledgement |
| **First spoken response** | Time from submitting a task to the first status announcement. The target median is ≤ 3 s. Record whether the participant's screen reader or AccessPilot's own spoken status delivered it | History “Submit to first status announcement” and “Spoken status on” columns; note which channel spoke |

**Secondary measures:**
- Time on task.
- Errors, such as wrong control or misheard command.
- Perceived workload: NASA-TLX raw, or a short Likert scale.
- A short open interview: what was confusing, and what the participant trusted or didn't trust.

## 6. Procedure (about 60 minutes)

1. Consent, demographics (assistive technology used, experience), and device setup.
2. 5-minute familiarisation: explore the New Task page freely. Explain demo mode.
3. Tasks T1 to T5 in order. Think-aloud is optional; don't push it during the timed parts.
4. Comprehension questions after T2 and after T5.
5. Workload questionnaire and short interview.
6. Debrief: explain the simulation and what AccessPilot does and does not do (it never enters passwords or solves CAPTCHAs).

## 7. Analysis and reporting

- Report each measure per task and per assistive-technology group: n, the median and range for times, and counts for interventions.
- Give confidence intervals only where the sample supports them.
- Quote comprehension answers verbatim (pseudonymised).
- List usability problems with severity and the WCAG criterion where relevant. Feed them back into `accessibility-test-report.md`.
- **State the limitations:** a simulated backend, a small sample, the lab setting, and that demo timings are not backend performance.

## 8. Facilitator checklist

- [ ] Ethics approval reference recorded
- [ ] Demo mode banner visible; correct scenario selected for each task
- [ ] Participant's own assistive technology and settings confirmed
- [ ] No recording unless approved and consented
- [ ] History timings copied into the pseudonymous notes, then the browser tab closed
- [ ] Intervention coding sheet completed per task
