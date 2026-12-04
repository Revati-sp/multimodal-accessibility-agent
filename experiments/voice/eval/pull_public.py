"""Build small public-data smoke-test manifests from datasets you have already downloaded.

These are **smoke tests**, reported separately from our pilot, and **not** the official benchmark
protocols (plan section 5.1). Nothing is downloaded here: get the data from its official source,
check its license, then point this script at the extracted folder.

    # Speech Commands v2 (CC BY 4.0): ~10 "stop" clips + ~10 non-command words, from the TEST split
    PYTHONPATH=. python -m experiments.voice.eval.pull_public speech-commands \\
        --root ~/datasets/speech_commands_v0.02 --out experiments/voice/manifests/public --per-class 10

    # SLURP (CC BY-NC 4.0, non-commercial): calendar_set + other-scenario utterances from test.jsonl
    PYTHONPATH=. python -m experiments.voice.eval.pull_public slurp \\
        --jsonl ~/datasets/slurp/dataset/slurp/test.jsonl --audio ~/datasets/slurp/audio/slurp_real \\
        --out experiments/voice/manifests/public --per-class 10

Mappings (ours, lossy, stated in every report):
- Speech Commands ``stop`` -> STOP with an active task (``public_command_word``); the words in
  NON_COMMAND_WORDS -> CONVERSATION with an active task (``public_non_command_word``). Words that
  could be read as commands ("go", "no", "yes", "off", ...) are not used. Clips are 1 s with no
  word timing, so command onset/end are ESTIMATED from frame energy (``timing: estimated``).
- SLURP ``calendar_set`` -> CREATE_TASK with no active task; utterances from NON_TASK_SCENARIOS ->
  CONVERSATION with an active task (speech not addressed to the running task). Intent only: SLURP's
  date entities are not resolved against a reference clock, so no gold slots are given.
"""
from __future__ import annotations

import argparse
import array
import json
import random
import sys
import wave
from pathlib import Path
from typing import Any

from experiments.voice.eval.convert import ConversionError, convert
from experiments.voice.interface import FRAME_SAMPLES
from experiments.voice.manifest import load_manifest

REFERENCE_CLOCK = '2026-12-01T10:00:00-08:00'
NON_COMMAND_WORDS = ('bed', 'bird', 'cat', 'dog', 'house', 'tree', 'happy', 'wow', 'marvin', 'sheila')
NON_TASK_SCENARIOS = ('weather', 'music', 'news', 'cooking', 'transport', 'general')
ENERGY_THRESHOLD = 0.15  # fraction of the loudest frame's RMS that counts as speech


def estimate_word_span(path: Path) -> tuple[int, int] | None:
    """(onset_ms, end_ms) of the loud region of a 16 kHz mono 16-bit clip, by 20 ms frame RMS."""
    with wave.open(str(path), 'rb') as w:
        data = array.array('h')
        data.frombytes(w.readframes(w.getnframes()))
    if sys.byteorder == 'big':
        data.byteswap()
    rms = []
    for i in range(0, len(data), FRAME_SAMPLES):
        chunk = data[i:i + FRAME_SAMPLES]
        rms.append((sum(s * s for s in chunk) / len(chunk)) ** 0.5 if chunk else 0.0)
    peak = max(rms, default=0.0)
    if peak <= 0:
        return None
    loud = [i for i, r in enumerate(rms) if r >= ENERGY_THRESHOLD * peak]
    onset, end = loud[0] * 20, (loud[-1] + 1) * 20
    duration = len(data) * 1000 // 16000
    return onset, min(end, duration)


def speech_commands(root: Path, out: Path, *, per_class: int = 10, seed: int = 0,
                    overwrite: bool = False) -> Path:
    root = Path(root)
    listing = root / 'testing_list.txt'
    if not listing.is_file():
        raise SystemExit(f'{listing} not found: point --root at the extracted Speech Commands v2 folder')
    test_files = sorted(line.strip() for line in listing.read_text().splitlines() if line.strip())
    rng = random.Random(seed)
    stops = [f for f in test_files if f.split('/')[0] == 'stop']
    others = [f for f in test_files if f.split('/')[0] in NON_COMMAND_WORDS]
    chosen = [('stop', f) for f in rng.sample(stops, min(per_class, len(stops)))] + \
             [('other', f) for f in rng.sample(others, min(per_class, len(others)))]
    lines = []
    for n, (kind, rel) in enumerate(sorted(chosen, key=lambda c: c[1]), start=1):
        word, name = rel.split('/')
        clip_id = f'sc-{word}-{n:03d}'
        target = out / 'clips' / f'{clip_id}.wav'
        try:
            convert(root / rel, target, overwrite=overwrite)
        except ConversionError as exc:
            raise SystemExit(f'{rel}: {exc}') from None
        span = estimate_word_span(target)
        line: dict[str, Any] = {
            'clip_id': clip_id, 'file': f'clips/{clip_id}.wav', 'source': 'speech_commands',
            'speaker_id': f'sc-{name.split("_")[0][:8]}', 'active_task': True,
            'reference_clock': REFERENCE_CLOCK, 'transcript': word, 'noise_condition': 'clean',
            'notes': f'Speech Commands v2 test split: {rel}',
        }
        if kind == 'stop':
            if span is None:
                continue  # silent file: cannot place the command
            line.update(category='public_command_word', gold_intent='STOP', timing='estimated',
                        command_onset_ms=span[0], command_offset_ms=span[1])
        else:
            line.update(category='public_non_command_word', gold_intent='CONVERSATION')
        lines.append(line)
    return _write_manifest(out / 'speech_commands_smoke.jsonl', lines)


def slurp(jsonl: Path, audio: Path, out: Path, *, per_class: int = 10, seed: int = 0,
          overwrite: bool = False) -> Path:
    records = [json.loads(line) for line in Path(jsonl).read_text().splitlines() if line.strip()]
    calendar, other = [], []
    for rec in records:
        intent = rec.get('intent') or f'{rec.get("scenario")}_{rec.get("action")}'
        if not rec.get('recordings'):
            continue
        if intent == 'calendar_set':
            calendar.append(rec)
        elif rec.get('scenario') in NON_TASK_SCENARIOS:
            other.append(rec)
    key = lambda r: str(r.get('slurp_id'))  # noqa: E731
    rng = random.Random(seed)
    chosen = [('task', r) for r in rng.sample(sorted(calendar, key=key), min(per_class, len(calendar)))] + \
             [('other', r) for r in rng.sample(sorted(other, key=key), min(per_class, len(other)))]
    lines = []
    for kind, rec in sorted(chosen, key=lambda c: key(c[1])):
        clip_id = f'slurp-{rec["slurp_id"]}'
        recording = sorted(r['file'] for r in rec['recordings'])[0]
        target = out / 'clips' / f'{clip_id}.wav'
        try:
            convert(Path(audio) / recording, target, overwrite=overwrite)
        except ConversionError as exc:
            raise SystemExit(f'{recording}: {exc}') from None
        lines.append({
            'clip_id': clip_id, 'file': f'clips/{clip_id}.wav', 'source': 'slurp',
            'category': 'public_spoken_intent', 'speaker_id': 'slurp-unknown',
            'active_task': kind == 'other', 'reference_clock': REFERENCE_CLOCK,
            'transcript': rec['sentence'].lower(), 'noise_condition': 'clean',
            'gold_intent': 'CREATE_TASK' if kind == 'task' else 'CONVERSATION',
            'notes': f'SLURP {rec.get("intent") or rec.get("scenario")} ({recording}); intent mapping is ours',
        })
    return _write_manifest(out / 'slurp_smoke.jsonl', lines)


def _write_manifest(path: Path, lines: list[dict[str, Any]]) -> Path:
    if not lines:
        raise SystemExit('no clips selected: check the dataset folder')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
    load_manifest(path)  # validate what was written
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build public smoke-test manifests from local datasets.')
    sub = parser.add_subparsers(dest='dataset', required=True)
    sc = sub.add_parser('speech-commands')
    sc.add_argument('--root', type=Path, required=True)
    sl = sub.add_parser('slurp')
    sl.add_argument('--jsonl', type=Path, required=True)
    sl.add_argument('--audio', type=Path, required=True)
    for p in (sc, sl):
        p.add_argument('--out', type=Path, required=True)
        p.add_argument('--per-class', type=int, default=10)
        p.add_argument('--seed', type=int, default=0)
        p.add_argument('--overwrite', action='store_true')
    args = parser.parse_args(argv)
    if args.dataset == 'speech-commands':
        path = speech_commands(args.root, args.out, per_class=args.per_class, seed=args.seed, overwrite=args.overwrite)
    else:
        path = slurp(args.jsonl, args.audio, args.out, per_class=args.per_class, seed=args.seed,
                     overwrite=args.overwrite)
    print(f'wrote {path} ({sum(1 for _ in path.open())} clips)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
