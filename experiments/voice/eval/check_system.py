"""Check that a teammate's system plugs into the evaluator, on a few clips, before the real run.

    PYTHONPATH=. python -m experiments.voice.eval.check_system M1 \\
        --manifest experiments/voice/manifests/pilot.jsonl --limit 5

It loads the system from ``systems.REGISTRY``, checks the interface, runs it on the first clips
(virtual clock, nothing written to results/), and prints what each clip produced. Exit codes:
0 = ready, 1 = runs but has problems to fix, 2 = cannot load (would be NOT_RUN).
"""
from __future__ import annotations

import argparse
from pathlib import Path

from experiments.voice.eval.runner import run_trial
from experiments.voice.eval.trial import OK
from experiments.voice.interface import VoiceSystem, system_info
from experiments.voice.manifest import load_manifest
from experiments.voice.systems import SystemUnavailable, load_system

# What describe() should report so metadata.json is complete (plan section 5.3).
RECOMMENDED_INFO = ('version', 'model', 'weights', 'license', 'inference', 'device')


def check(name: str, manifest_path: Path, *, limit: int = 5, mode: str = 'virtual', out=print) -> int:
    try:
        system = load_system(name)
    except (SystemUnavailable, KeyError) as exc:
        out(f'NOT READY: {exc}')
        return 2
    except Exception as exc:  # noqa: BLE001
        out(f'NOT READY: {name} failed to initialise: {type(exc).__name__}: {exc}')
        return 2
    problems, warnings = [], []
    if not isinstance(system, VoiceSystem):
        problems.append('does not implement VoiceSystem (name, reset, feed, finish)')
    if getattr(system, 'is_test_double', False):
        warnings.append('this is a test double: it reads gold labels and is never a result')
    info = system_info(system)
    missing = [k for k in RECOMMENDED_INFO if k not in info]
    if missing:
        warnings.append(f'describe() should also report: {", ".join(missing)}')
    if info.get('inference') not in (None, 'local', 'hosted'):
        problems.append(f"describe()['inference'] must be 'local' or 'hosted', got {info.get('inference')!r}")

    manifest = load_manifest(manifest_path)
    clips = manifest.clips[:limit]
    finals = 0
    out(f'{name}: {info}')
    for clip in clips:
        trial = run_trial(system, manifest, clip, mode=mode)
        last = next((d for d in reversed(trial.detections) if d.is_final), None)
        finals += last is not None
        detail = (f'{last.intent} {dict(last.slots) or ""} "{last.transcript or ""}"' if last else 'no final detection')
        out(f'  {clip.clip_id:<14} {trial.status:<5} gold {clip.gold_intent:<12} -> {detail}  '
            f'[{len(trial.detections)} detections, {trial.processing_ms:.0f} ms compute for {clip.duration_ms} ms audio]')
        if trial.status != OK:
            problems.append(f'{clip.clip_id}: {trial.error}')
    if clips and not finals:
        problems.append('no final detection on any clip: every clip would score as NONE')
    for w in warnings:
        out(f'WARNING: {w}')
    for p in problems:
        out(f'PROBLEM: {p}')
    out('READY' if not problems else 'NOT READY')
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Check that a voice system plugs into the evaluator.')
    parser.add_argument('system')
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--mode', choices=('virtual', 'realtime'), default='virtual')
    args = parser.parse_args(argv)
    return check(args.system, args.manifest, limit=args.limit, mode=args.mode)


if __name__ == '__main__':
    raise SystemExit(main())
