# E1: audio-native open-weight model (Yukta)

`E1` = **Qwen2.5-Omni-3B**, run locally (Apple M5 Pro 24 GB, MPS, bf16), audio in, text out
(talker disabled), greedy decoding. Whole-utterance: buffers in `feed`, answers once in `finish`.
Licence: **qwen-research** (model card). Not claimed as a live end-to-end agent.

| File | What |
|---|---|
| `e1_core.py` | prompt, answer parsing, VoiceSystem logic; no torch (unit-tested anywhere) |
| `e1.py` | loads the real model; registered as `E1` in `systems.py` (line already there) |
| `tests/test_e1.py` | 16 tests with a fake backend |
| `make_tts_smoke.py` | 8 macOS-`say` clips + manifest for a system check only (not pilot data) |

Honesty rules: the model never sees gold labels or transcripts; unparseable output or an unknown
intent raises `E1OutputError` (trial = ERROR, counted wrong); unnormalized slot values are dropped
and noted in `raw`.

## Setup (separate venv so the platform venv is untouched)

```bash
python3 -m venv .venv-e1 && source .venv-e1/bin/activate
pip install torch numpy accelerate "transformers>=4.52" pytest
python -c "from transformers import Qwen2_5OmniForConditionalGeneration; print('ok')"
# if that fails (KeyError 'qwen2_5_omni' / ImportError), use the model card's build instead:
#   pip install git+https://github.com/huggingface/transformers@v4.51.3-Qwen2.5-Omni-preview
hf download Qwen/Qwen2.5-Omni-3B      # or: huggingface-cli download Qwen/Qwen2.5-Omni-3B
```

## Check and run

```bash
PYTHONPATH=. python -m experiments.voice.end_to_end.make_tts_smoke
PYTHONPATH=. python -m experiments.voice.eval.check_system E1 --manifest experiments/voice/end_to_end/smoke/tts_smoke.jsonl --limit 8
```

Known gaps: no streaming/partial detections (E1 answers after the clip ends); MPS speed and memory
not yet measured; Disha's tests `test_real_systems_not_built_yet_are_unavailable_with_reason` and
`test_missing_system_is_not_ready` assume E1 does not exist, so they fail where torch is installed.
