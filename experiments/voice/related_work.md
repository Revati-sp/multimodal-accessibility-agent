# Related-work matrix (8–10 papers)

**Status: template. Nothing below is verified yet.** Fill each row from the paper itself (methods
and evaluation sections), not from an abstract or an AI summary. A row counts as checked only when
the "Checked by" column has a name and the citation was copied from the official page.

Columns follow the team plan (sections 10–11). "Difference from our hypothesis" must be specific,
for example *"detects a wake word before a request; does not test STOP during a running tool call"*.

| # | Paper / year | Official link (verify) | Released code / data | Task | Baselines | Evaluation conditions | Reported metric | Tested limitation | Exact difference from our hypothesis | Reproduction feasibility | Checked by |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Audio2Tool | | | spoken tool calling | | | | | | | |
| 2 | Full-Duplex-Bench (v3) | | | turn-taking, interruption | | | | | | | |
| 3 | Moshi (Kyutai) | candidate: arXiv 2410.00037 | | full-duplex speech model | | | | | | | |
| 4 | Qwen2.5-Omni technical report / model card | candidate: arXiv 2503.20215 | | audio-native model (our E1) | | | | | | | |
| 5 | whisper_streaming / LocalAgreement | candidate: arXiv 2307.14743 | | streaming ASR policy | | | | | | | |
| 6 | Speech Commands v2 | candidate: arXiv 1804.03209 | | keyword spotting dataset | | | | | | | |
| 7 | SLURP | candidate: EMNLP 2020 | | spoken intent and slots | | | | | | | |
| 8 | tau2-bench | candidate: arXiv 2506.07982 | | stateful agent evaluation | | | | | | | |
| 9 | Joi-Bench-Task | | | voice task coordination | | | | | | | |
| 10 | Streaming keyword spotting / two-stage detection (pick one representative paper) | | | early command detection | | | | | | | |

"Candidate" identifiers are from memory and must be checked on the official page before use.

## What we may claim after this table is filled

- RQ1 is a comparison study, not a new algorithm.
- RQ2's two-speed idea overlaps with keyword spotting and dual-path detection (rows 5, 10). A
  novelty claim needs the specific mechanism (task-state-aware gating of STOP/PAUSE while a tool
  call is in flight), a matched strong baseline, held-out scenarios and an accuracy-vs-latency
  trade-off. Until then the pitch says **"we are testing whether"**, not "we propose a novel".
