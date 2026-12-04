# AccessPilot: open-weight voice control for an agent that is already acting

**CMPE 295A · December 4, 2026 · preliminary milestone.** No performance improvement or novelty
is claimed yet.

## Pitch (approved draft)

AccessPilot investigates how reliably open-weight voice architectures understand and act on spoken
interruptions and corrections during digital-task execution, comparing modular and audio-native
models under the same evaluation conditions. We are testing whether a task-state-aware, two-speed
interruption-control method can reduce response delay without increasing false stops, and
measuring how speech errors propagate into tool actions.

## Research questions

- **RQ1 (comparison):** where do modular speech recognition + intent handling and an audio-native
  model differ, and at what latency and compute cost? M1 vs E1 also differs in language
  understanding; M2 (ASR + text LLM) follows.
- **RQ2 (candidate contribution, hypothesis):** a task-state-aware early STOP/PAUSE policy vs
  full-utterance, chunked, streaming-stabilization and two-stage baselines.
- **RQ3 (consequences):** how often misrecognized or revised instructions cause wrong calendar
  changes, duplicates or false "done" messages.

## What we ran (fill from the generated tables only)

- Data: `<n>` own clips across `<k>` categories, `<speakers>` speakers, labels audited
  (`manifest audit`); public smoke tests reported separately.
- Systems: M1 `<model + version>` (local), M1-F, E1 `<ran locally / hosted feasibility run / NOT_RUN: reason>`.
- Hardware: `<from metadata.json>`. Run: `results/<run_id>/`, commit `<sha>`.

**Results:** paste T1 from `results/<run_id>/tables.md` unchanged, with `n` and intervals.

## Limitations

- `<n>` clips: wide intervals; per-category counts are small.
- Team voices, scripted utterances; no barge-in over the agent's own speech yet.
- Latency is measured in replay on one machine; the 1 s threshold is a project target.
- Systems that did not run are listed as NOT_RUN with the reason.

## Next (weeks 2–4)

M2 and fixed/LocalAgreement chunking baselines; one official benchmark protocol (SLURP split);
M4 only after baselines; voice-to-mock-calendar execution (RQ3); weekly advisor updates.

## Related work

8–10 papers in `experiments/voice/related_work.md` (checked citations only).
