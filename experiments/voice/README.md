# Voice control layer experiments

**Status:** the evaluation pipeline is built (shared contract, label audit, audio reader, runner, scorer, result files). One scored run exists. It is a synthetic smoke test, not a model comparison and not the Faster-Whisper → Gemma → Google Calendar demonstration.

## Scored run: eight synthetic clips (2026-12-04)

Result directory: [`results/20261204T190430Z-d16a9b/`](results/20261204T190430Z-d16a9b/). Do not edit `tables.md` by hand.

```text
python -m experiments.voice.eval.runner \
  --manifest experiments/voice/end_to_end/smoke/tts_smoke.jsonl \
  --systems ORACLE,M1,M1-F --repeats 1 --warmup 1
```

Eight macOS `say` clips (`tts-01`–`tts-08`, speaker `s00`, estimated timing). The manifest notes say “system check only.” The wav files are git-ignored and are not in this checkout. Hardware recorded in that run: Apple M5, 10 cores, 16 GB, no CUDA. Commit `3794017abb`, branch `feat/disha-voice-eval`, dirty tree.

| System | Kind | Intent | Slot exact | WER | Final latency p50 | RTF mean |
|---|---|---|---|---|---|---|
| ORACLE | test double, not a model | 8/8 | 2/2 | 0.0% | 6 ms (n=2) | 0.001 |
| M1 | local Faster-Whisper small, segment then intent rules | 4/8 | 0/2 | 14.3% (n=8) | 923 ms (n=2) | 0.726 |
| M1-F | same weights, one transcript for the whole clip | 4/8 | 0/2 | 14.3% (n=8) | 926 ms (n=2) | 0.746 |

M1 and M1-F each caught 2/2 STOP/PAUSE clips and missed the three `clean_request` clips and the one correction. Wilson intervals are wide. p95 is not reported because n is under 20. ORACLE reads the gold labels. It checks the scorer.

**Qwen2.5-Omni (E1) has not been evaluated.** It is registered in `systems.py` and was not in this command. There is no E1 row in this result. A run that cannot load the weights must be recorded as `NOT_RUN`, not as a score.

Also not scored: the 21-line pilot manifest (`manifests/pilot.jsonl`) has scripted labels and no wav files here. Public Speech Commands and SLURP smoke manifests are not in the tree. The research questions below are still unanswered.

## Planned pilot (not this smoke test)

These steps have not been scored. The pilot wav files are not in this checkout.

```bash
# 1. labels agree with transcripts and clock (fix or confirm every CHECK line)
PYTHONPATH=. python -m experiments.voice.manifest audit experiments/voice/manifests/pilot.jsonl
# 2. check each system on 5 clips (exit 0 = ready, 2 = would be NOT_RUN)
PYTHONPATH=. python -m experiments.voice.eval.check_system M1 --manifest experiments/voice/manifests/pilot.jsonl
# 3. the pilot, real-time replay, ORACLE kept as a sanity row (it must score 100%)
PYTHONPATH=. python -m experiments.voice.eval.runner --manifest experiments/voice/manifests/pilot.jsonl \
    --systems ORACLE,M1,M1-F,E1 --repeats 1 --warmup 1
# 4. public smoke tests, separately (after downloading the data yourself)
PYTHONPATH=. python -m experiments.voice.eval.runner --manifest experiments/voice/manifests/public/speech_commands_smoke.jsonl --systems M1,E1
```

Team plan: *AccessPilot — Corrected Voice Research and December 4 Submission Plan* (sections 5–6).

## Research questions (hypotheses, nothing established yet)

- **RQ1:** on which categories of spoken commands does a modular pipeline (VAD → speech
  recognition → intent rules) behave differently from an audio-native model, at what latency and
  compute cost? M1 vs E1 is not a test of architecture alone (language understanding differs too);
  M2 (ASR → text LLM) follows in week 2.
- **RQ2:** can a task-state-aware early-control policy catch STOP/PAUSE quickly without more false
  stops than full-utterance, chunked, streaming-stabilization and simple two-stage baselines?
  Keyword spotting / dual-path detection is prior art; no novelty is claimed.
- **RQ3:** how often do misrecognized or revised instructions cause wrong calendar changes,
  duplicates or false "done" messages?

## Folders

| Path | Part | What |
|---|---|---|
| `interface.py`, `manifest.py`, `systems.py` | Shared experiment contract; change only with review by every layer | shared contract and system registry |
| `eval/` | Evaluation harness | runner, scorer, tables, fake systems, audio reader and converter |
| `modular/`, `demo.py` | Modular pipeline (ASR + intent rules) | M1, M1-F, later M4 |
| `end_to_end/` | Audio-native model | E1, later M2 text-LLM stage |
| `tts/` | Speech output | speech output (optional for Friday) |
| `manifests/` | Clip manifests (pilot clips, public smoke tests) | `pilot.jsonl` etc.; audio is not in git |
| `results/<run_id>/` | generated | `trials.csv`, `detections.jsonl`, `summary.csv`, `metadata.json`, `tables.md` |

Audio is git-ignored (`.gitignore` here). Consented recordings live in the shared drive, never in
the public repo.

## 1. Clip manifest (`manifests/pilot.jsonl`, one JSON object per line)

The manifest is for the evaluator only: **never pass `gold_intent`, `gold_slots` or `transcript` to
a model.**

```json
{"clip_id":"ap-0042","file":"clips/ap-0042.wav","source":"accesspilot","category":"mid_sentence_correction","speaker_id":"s03","active_task":true,"execution_phase":"waiting_on_tool","reference_clock":"2026-12-01T10:00:00-08:00","transcript":"add it on friday no actually thursday","gold_intent":"CORRECT","gold_slots":{"date":"2026-12-03"},"command_onset_ms":1840,"command_offset_ms":2310,"noise_condition":"clean"}
```

| Field | Rule |
|---|---|
| `file` | relative to the manifest; **16 kHz mono 16-bit PCM WAV** (convert first, see 4) |
| `source` | own: `accesspilot`, `tts`; public: `speech_commands`, `slurp`. **Public and own clips go in separate manifests** (public = smoke tests, reported separately, never one headline number) |
| `category` | own: `clean_request`, `date_time`, `stop_pause_active`, `mid_sentence_correction`, `backchannel`, `multi_part`, `task_replay`, `barge_in`; public: `public_command_word`, `public_non_command_word`, `public_spoken_intent` |
| `speaker_id` | anonymous (`s01`…), never a name |
| `active_task`, `execution_phase` | whether a task is running; phase (`planning`, `executing`, `waiting_on_tool`, `speaking`, `verifying`) only when it is |
| `reference_clock` | ISO 8601 **with UTC offset**; every date label is derived from it |
| `transcript` | what was said; **write numbers as digits** ("4:30 pm", "the 3rd") so labels can be audited |
| `gold_intent` | frozen enum: `CREATE_TASK`, `PAUSE`, `RESUME`, `STOP`, `STATUS`, `CORRECT`, `APPROVE`, `REJECT`, `CONVERSATION` (back-channels are `CONVERSATION`) |
| `gold_slots` | frozen schema: `date` `YYYY-MM-DD`, `time` `HH:MM` (24 h), `person`, `remind_offset_minutes`; for a correction, the **final** value |
| `command_onset_ms`, `command_offset_ms` | start/end of the spoken command; **required for PAUSE/STOP** |
| `noise_condition` | `clean` (default) or what was mixed in |
| `timezone` *(optional, proposed addition)* | IANA zone. The date resolver (`services/speech_intent/dates.py`) needs one; the plan's example has none. If absent, `America/Los_Angeles` is used, recorded as defaulted, and the clock's offset must match it |
| `timing`, `notes` *(optional)* | `labelled` (default) or `estimated` (computed timings, reported apart) |

`load_manifest()` names the line for: unknown or misspelled fields, missing fields, duplicate ids,
wrong audio format, a command end past the audio, a clock offset that does not match the zone,
STOP/PAUSE without timing, `stop_pause_active` that is not PAUSE/STOP with an active task, and
mixed public/own clips.

### Label audit (run before every scoring run)

```bash
PYTHONPATH=. python -m experiments.voice.manifest audit experiments/voice/manifests/pilot.jsonl
```

Checks each label against its transcript and reference clock: the weekday and day number of the
gold date, "today"/"tomorrow", the gold time, a gold date before the reference date, and dates or
times that were said but not labelled. In corrections ("no", "actually", "instead") the **last**
value said must match. Exit code 0 = labels OK, 1 = issues to fix or confirm, 2 = invalid manifest.
A second reviewer still checks the pilot labels by ear; the audit only catches inconsistencies.

## 2. System interface (`interface.py`, plan section 5.2)

```python
class VoiceSystem(Protocol):
    name: str
    def reset(self, active_task: bool, reference_clock: str) -> None: ...
    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]: ...
    def finish(self) -> list[Detection]: ...

Detection(audio_end_ms, intent, slots={}, transcript=None, is_final=True, raw=None, emitted_wall_ms=None)
```

- Frames are 20 ms (640 bytes of 16-bit PCM at 16 kHz). `audio_end_ms` is the frame's **end**
  (20, 40, …); the last frame is zero-padded.
- **`emitted_wall_ms` is stamped by the runner** (monotonic time since playback start, taken when
  the detection is returned), so a slow system cannot under-report its lag. Systems leave it None.
  This is why it is the last field with a default, unlike the plan's listing.
- `is_final=False` = first partial detection; reported separately from the final confirmation.
- `raw` = the model's raw response or parse-failure text, logged in `detections.jsonl`.
- Slots must be returned normalized; `Detection` rejects anything else.
- A whole-utterance system buffers in `feed` and answers in `finish`; it is still scored on wall time.
- Optional extras, passed only if your `reset` names them (or takes `**context`): `timezone`,
  `execution_phase`. `describe()` is optional: return model id, weights commit, license, prompt,
  seed, decoding parameters, retry policy, device, and `local` or `hosted`.
- Real systems never see gold labels. Only test doubles (`is_test_double = True`) are given the clip.

To add a system: put the class in your folder and its line in `REGISTRY` (`systems.py`). `M1`, `M1-F` and `E1` are registered. Only M1 and M1-F have a scored smoke run. If a system cannot load, it is reported `NOT_RUN` with the reason.

## 3. Fake systems (`eval/fake_systems.py`, test doubles only, never results)

| Name | Behaviour | Checks |
|---|---|---|
| `ORACLE` | perfect answer; a command reported `delay_ms` after the command word ends | latency and accuracy are measured exactly |
| `ALWAYS_STOP` | STOP on the first frame | false stops counted |
| `SILENT` | never answers | missed commands counted |
| `SlowSystem` | sleeps per frame, slower than real time | real-time replay shows the lag |
| `RaisingSystem` | raises on chosen clips | one bad clip does not stop a run |

## 4. Audio: frames and conversion (`eval/audio.py`, `eval/convert.py`)

`iter_frames(path)` yields `(audio_end_ms, frame)`, one frame at a time; no sample is changed or
dropped. A file whose length changed since the manifest was loaded is rejected. Other formats are
**rejected, never converted during a run**. Convert first:

```bash
PYTHONPATH=. python -m experiments.voice.eval.convert raw/*.wav --out-dir experiments/voice/manifests/clips
```

| Source | How |
|---|---|
| already 16 kHz mono 16-bit | copied unchanged |
| 16 kHz WAV, stereo and/or 8/24/32-bit | pure Python: channels averaged (half away from zero), top 16 bits kept |
| other sample rate, FLAC, MP3, M4A, WebM/Opus (browser `MediaRecorder`), float WAV | ffmpeg (`brew install ffmpeg`) |

Each conversion is appended to `conversion_log.jsonl` in the output folder: file names (no local
paths), method, source format, output duration / sample rate / channels, SHA-256 of both files.
Existing outputs are not overwritten without `--overwrite`.

## 5. Runner (`eval/runner.py`)

- `--mode realtime` (default, for results): a replay thread releases each frame when its end has
  been played (playback start + `audio_end_ms`); the system is fed in order, so a system slower
  than real time falls behind and that lag is in its latency. `--mode virtual` does the same
  arithmetic on a virtual clock without sleeping (tests, quick checks).
- The runner stamps `emitted_wall_ms` on every detection; a system's own value is overwritten.
- Refuses to run if the label audit finds issues, unless `--allow-label-issues` (recorded in
  `metadata.json` and the tables).
- `--warmup N` unscored warm-up trials per system (default 1); `--repeats N`; `--limit N`.
- A system that cannot load or fails to initialise is `NOT_RUN` with the reason; a clip that
  raises, returns the wrong type, or whose audio changed is `ERROR` and the run continues.
- Only test doubles are given the clip (`prime`); real systems get `active_task`,
  `reference_clock` and, if they ask, `timezone` and `execution_phase`.
- `--system-arg NAME.key=value` passes settings to a system's constructor.

## 6. Metrics (`eval/scorer.py`, plan section 6; fixed before any results)

| Metric | Definition |
|---|---|
| Intent accuracy | last **final** detection's intent = gold; no final detection or ERROR = wrong; NOT_RUN excluded and listed. Wilson 95% interval, `k/n` |
| Slot exact match | every gold slot equals the prediction (extra predicted slots ignored); field-level accuracy for date, time, person, offset |
| Correction success | CORRECT clips with intent CORRECT and all slots right |
| Missed critical command | PAUSE/STOP clip with no PAUSE/STOP detection emitted by `command_offset_ms + window` (default 3000 ms, `--window-ms`); reported apart from misclassification |
| Premature stop | a PAUSE/STOP whose audio ended before the command began; counted, not used for latency |
| False stops / min | PAUSE/STOP events on clips whose gold is not PAUSE/STOP, per minute of **that** non-command audio; a partial confirmed by its final is one event; count and minutes shown |
| Observed control latency | first PAUSE/STOP `emitted_wall_ms` − `command_offset_ms`; for the first partial and the first final separately; p50, p95 (p95 only when n ≥ 20) |
| Audio-context delay | that detection's `audio_end_ms` − `command_offset_ms` (no compute; may be negative) |
| ≤ 1 s target | latency ≤ 1000 ms over all command clips (missed = not within); a project target only |
| Retracted stops | partial PAUSE/STOP never confirmed by a final of the same intent |
| WER | (S + D + I) / reference words of the last transcript given; corpus-level; only clips with a transcript |
| RTF, memory | compute inside `feed`/`finish` ÷ audio duration; process peak RSS (cumulative), GPU peak only if CUDA is visible |

There is no controller yet, so "applied by the controller" is measured as the moment the runner
receives the detection. RQ3 (voice to mock calendar) will add the controller step.

## 7. Result files (`results/<run_id>/`, `eval/report.py`)

`trials.csv` (one row per system × clip × repeat, all metrics, raw output, errors),
`detections.jsonl` (every detection with wall stamps), `summary.csv` (per system, overall and per
category, `n` and intervals), `metadata.json` (git commit and dirty flag, manifest hash, systems'
`describe()`, settings, hardware, Python and package versions), `tables.md` (T1 overall, T2 by
category, one correct and one incorrect example per real system, NOT_RUN reasons, trial errors).
`tables.md` is generated **only from the CSV files**; regenerate it with
`python -m experiments.voice.eval.report results/<run_id>`. Fake rows are labelled "fake";
public manifests get a "smoke test, not the official benchmark" banner.

## 8. Public smoke tests (`eval/pull_public.py`)

Builds `manifests/public/speech_commands_smoke.jsonl` and `slurp_smoke.jsonl` from data **you
download yourself** (check licenses: Speech Commands CC BY 4.0, SLURP CC BY-NC 4.0). Test split
only, deterministic seed. Speech Commands: "stop" → STOP (onset/end **estimated** from frame
energy), unambiguous non-command words → CONVERSATION. SLURP: `calendar_set` → CREATE_TASK,
weather/music/news/cooking/transport/general → CONVERSATION with an active task; intent only, no
slots. These mappings are ours and lossy. SLURP audio is FLAC, so it needs ffmpeg.

## 9. System check (`eval/check_system.py`)

`python -m experiments.voice.eval.check_system NAME --manifest ... --limit 5` loads the system,
checks the interface and `describe()` (version, model, weights, license, `local`/`hosted`,
device), runs 5 clips and prints each prediction. Exit 0 ready, 1 problems, 2 cannot load.

## 10. Writing

`related_work.md` (matrix template, nothing verified yet) and `one_pager.md` (template; results
are pasted from `tables.md` only).

## Tests

```bash
PYTHONPATH=. pytest -q -rs experiments/voice/tests
```

No model and no recordings needed: tests write tiny synthetic WAVs to a temp folder. The ffmpeg
resampling test is skipped when ffmpeg is not installed (reason printed with `-rs`).

## Not built (later)

Voice-to-action controller and mock calendar execution (RQ3), seeded noise/echo augmentation,
speech-vs-intent error attribution, M2/M4.
