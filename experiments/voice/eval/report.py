"""Write a run's files and generate its tables from those files (team plan, section 5.3).

    results/<run_id>/trials.csv        one row per trial (system x clip x repeat), all metrics
    results/<run_id>/detections.jsonl  every detection with runner wall-time stamps and raw output
    results/<run_id>/summary.csv       per system, overall and per category, with n and 95% CIs
    results/<run_id>/metadata.json     commit, manifest hash, systems, hardware, packages, settings
    results/<run_id>/tables.md         generated from summary.csv + trials.csv; never edited by hand

Regenerate the tables of an existing run (e.g. after a formatting change):
    PYTHONPATH=. python -m experiments.voice.eval.report experiments/voice/results/<run_id>
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any

from experiments.voice.eval.scorer import DEFAULT_WINDOW_MS, SLOT_KEYS, SUMMARY_FIELDS, TARGET_MS, score_trial, summarize
from experiments.voice.eval.trial import NOT_RUN
from experiments.voice.manifest import Manifest

TRIAL_FIELDS = (
    'clip_id', 'system', 'system_version', 'test_double', 'inference', 'repeat', 'status', 'error', 'mode',
    'category', 'source', 'speaker_id', 'active_task', 'execution_phase', 'noise_condition', 'timing',
    'gold_intent', 'gold_slots', 'audio_ms', 'has_command',
    'pred_intent', 'pred_slots', 'pred_transcript', 'raw', 'n_detections',
    'intent_correct', 'slots_exact', *(f'{k}_correct' for k in SLOT_KEYS), 'correction_success',
    'missed_command', 'premature_stops', 'latency_first_ms', 'latency_final_ms', 'audio_context_ms',
    'within_target', 'false_stops', 'retracted_stops', 'wer', 'wer_errors', 'wer_ref_words',
    'processing_ms', 'wall_total_ms', 'max_queue_lag_ms', 'rtf',
)
PACKAGES = ('numpy', 'torch', 'torchaudio', 'faster-whisper', 'ctranslate2', 'openai-whisper', 'transformers',
            'accelerate', 'silero-vad', 'onnxruntime', 'llama-cpp-python', 'vllm', 'piper-tts', 'soundfile')


def write_run(outcome: dict[str, Any], manifest: Manifest, *, out_root: Path, window_ms: float = DEFAULT_WINDOW_MS,
              command: str = '') -> Path:
    created = datetime.now(timezone.utc)
    run_id = f'{created:%Y%m%dT%H%M%SZ}-{manifest.sha256[:6]}'
    run_dir = Path(out_root) / run_id
    suffix = 1
    while run_dir.exists():
        suffix += 1
        run_dir = Path(out_root) / f'{run_id}-{suffix}'
    run_dir.mkdir(parents=True)

    rows = [score_trial(t, window_ms=window_ms) for t in outcome['trials']]
    not_run = {name: s['reason'] for name, s in outcome['systems'].items() if s['status'] == NOT_RUN}
    summary = summarize(rows, not_run=not_run)
    _write_csv(run_dir / 'trials.csv', TRIAL_FIELDS, rows)
    _write_csv(run_dir / 'summary.csv', SUMMARY_FIELDS, summary)
    with (run_dir / 'detections.jsonl').open('w', encoding='utf-8') as f:
        for t in outcome['trials']:
            f.write(json.dumps({'clip_id': t.clip.clip_id, 'system': t.system, 'repeat': t.repeat,
                                'status': t.status, 'error': t.error, 'frames': t.frames,
                                'detections': [_detection_json(d) for d in t.detections]}) + '\n')
    meta = {
        'run_id': run_dir.name, 'created_utc': created.isoformat(timespec='seconds'), 'command': command,
        'git': _git(),
        'manifest': {'file': _relative(manifest.path), 'sha256': manifest.sha256,
                     'clips_in_manifest': len(manifest.clips), 'clips_run': len(outcome['clips']),
                     'public_smoke_test': manifest.is_public,
                     'estimated_timing_clips': sum(c.timing == 'estimated' for c in outcome['clips']),
                     'default_timezone_clips': sum(c.timezone_source == 'default' for c in outcome['clips']),
                     'label_issues_allowed': [f'{i.clip_id}: {i.message}' for i in outcome['issues']]},
        'settings': {'mode': outcome['mode'], 'repeats': outcome['repeats'], 'warmup_per_system': outcome['warmup'],
                     'window_ms': window_ms, 'latency_target_ms': TARGET_MS, 'frame_ms': 20,
                     'clock': 'time.perf_counter, stamped by the runner when a detection is returned'},
        'systems': outcome['systems'],
        'hardware': _hardware(), 'python': sys.version.split()[0], 'packages': _packages(),
        'notes': ['Fake systems (test_double) read gold labels; they check the evaluator and are not results.',
                  'peak_rss_mb is the process peak so far, cumulative over systems run earlier in this run.'],
    }
    (run_dir / 'metadata.json').write_text(json.dumps(meta, indent=2, default=str) + '\n')
    write_tables(run_dir)
    return run_dir


def _detection_json(d) -> dict[str, Any]:
    out = dataclasses.asdict(d)
    out['slots'] = dict(d.slots)
    return out


def _write_csv(path: Path, fields, rows) -> None:
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(fields), extrasaction='raise')
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _cell(row.get(k)) for k in fields})


def _cell(value: Any) -> Any:
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return value


def _read_csv(path: Path) -> list[dict[str, Any]]:
    with path.open(newline='', encoding='utf-8') as f:
        return [{k: _parse(v) for k, v in row.items()} for row in csv.DictReader(f)]


def _parse(value: str) -> Any:
    if value == '':
        return None
    if value in ('true', 'false'):
        return value == 'true'
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    return value


# --- tables --------------------------------------------------------------------------------------

def write_tables(run_dir: Path) -> Path:
    """Build tables.md only from the run's CSV and metadata files."""
    run_dir = Path(run_dir)
    summary = _read_csv(run_dir / 'summary.csv')
    trials = _read_csv(run_dir / 'trials.csv')
    meta = json.loads((run_dir / 'metadata.json').read_text())
    overall = [s for s in summary if s['group'] == 'ALL']
    public = meta['manifest']['public_smoke_test']
    lines = [f'# Voice evaluation results: {meta["run_id"]}', '',
             'Generated by `experiments/voice/eval/report.py` from `summary.csv` and `trials.csv`. '
             '**Do not edit by hand.**', '']
    if public:
        lines += ['> **Public-data smoke test** on a small sample. This is not the official benchmark '
                  'protocol, and these numbers are not comparable with published results or with our pilot.', '']
    m = meta['manifest']
    lines += [f'- Manifest `{m["file"]}`: {m["clips_run"]} clips (sha256 `{m["sha256"][:12]}`)'
              + (f', {m["estimated_timing_clips"]} with estimated timing' if m['estimated_timing_clips'] else ''),
              f'- Mode `{meta["settings"]["mode"]}`, {meta["settings"]["repeats"]} repeat(s), '
              f'{meta["settings"]["warmup_per_system"]} unscored warm-up per system, '
              f'missed-command window {meta["settings"]["window_ms"]:g} ms',
              f'- Hardware: {meta["hardware"].get("summary", "unknown")}; '
              f'commit `{(meta["git"].get("commit") or "unknown")[:10]}`'
              + (' (uncommitted changes)' if meta['git'].get('dirty') else ''), '']
    if any(s['test_double'] for s in overall):
        lines += ['Rows marked **fake** are test doubles that read the gold labels: they check the evaluator, '
                  'they are **not results**.', '']
    if m['label_issues_allowed']:
        lines += [f'Label audit issues were present and allowed for this run ({len(m["label_issues_allowed"])}); '
                  'see `metadata.json`.', '']

    lines += ['## T1. Overall', '',
              '| System | Kind | Trials ok/err | Intent acc. | Slot exact | Correction | Missed STOP/PAUSE | '
              'False stops | Latency first p50 / p95 | Latency final p50 / p95 | Audio-context p50 | '
              f'≤ {TARGET_MS / 1000:g} s target | WER | RTF mean |',
              '|' + '---|' * 14]
    for s in overall:
        kind = 'fake' if s['test_double'] else (s['inference'] or 'not stated')
        if s['status'] == NOT_RUN:
            lines.append(f'| {s["system"]} | — | **NOT_RUN**: {s["not_run_reason"]} |' + ' — |' * 11)
            continue
        lines.append('| ' + ' | '.join([
            s['system'], kind, f'{s["n_ok"]}/{s["n_error"]}',
            _rate(s, 'intent'), _rate(s, 'slots'), _rate(s, 'correction'),
            _count(s['missed_k'], s['command_n']), _false_stops(s),
            _pair(s, 'latency_first'), _pair(s, 'latency_final'), _ms(s['audio_context_p50'], s['audio_context_n']),
            _count(s['within_target_k'], s['command_n']), _plain(s['wer'], s['wer_n'], pct=True),
            _plain(s['rtf_mean'], s['rtf_n']),
        ]) + ' |')
    lines += ['', 'Rates: `k/n = %` with Wilson 95% interval. Latencies in ms from the end of the spoken command '
              '(wall clock, includes compute and queueing); p95 is shown only when n ≥ 20. Missed = no STOP/PAUSE '
              'within the window. False stops are per minute of non-command audio. The 1 s threshold is a '
              'project target, not a published standard.', '']

    systems = [s['system'] for s in overall if s['status'] != NOT_RUN]
    categories = sorted({s['group'].split(':', 1)[1] for s in summary if s['group'].startswith('category:')})
    if systems and categories:
        lines += ['## T2. Intent accuracy by category', '',
                  '| Category | ' + ' | '.join(systems) + ' |', '|' + '---|' * (len(systems) + 1)]
        by_key = {(s['system'], s['group']): s for s in summary}
        for cat in categories:
            cells = []
            for name in systems:
                s = by_key.get((name, f'category:{cat}'))
                cells.append(_count(s['intent_k'], s['intent_n']) if s and s['intent_n'] else '—')
            lines.append(f'| {cat} | ' + ' | '.join(cells) + ' |')
        lines.append('')

    real = [s for s in overall if s['status'] != NOT_RUN and not s['test_double']]
    if real:
        lines += ['## Examples (one correct, one incorrect per system)', '']
        for s in real:
            ok = [t for t in trials if t['system'] == s['system'] and t['status'] == 'OK']
            good = next((t for t in ok if t['intent_correct']), None)
            bad = next((t for t in trials if t['system'] == s['system'] and t['status'] != NOT_RUN
                        and not t['intent_correct']), None)
            lines.append(f'**{s["system"]}**')
            for label, t in (('correct', good), ('incorrect', bad)):
                if t is None:
                    lines.append(f'- {label}: none in this run')
                    continue
                lines.append(f'- {label}: `{t["clip_id"]}` ({t["category"]}) gold {t["gold_intent"]} '
                             f'{t["gold_slots"]} → predicted {t["pred_intent"] or "NONE"} {t["pred_slots"] or ""}'
                             + (f'; heard "{t["pred_transcript"]}"' if t['pred_transcript'] else '')
                             + (f'; {t["status"]}: {t["error"]}' if t['status'] != 'OK' else ''))
            lines.append('')

    not_run = [s for s in overall if s['status'] == NOT_RUN]
    if not_run:
        lines += ['## Not run', ''] + [f'- **{s["system"]}**: {s["not_run_reason"]}' for s in not_run] + ['']
    errors = [t for t in trials if t['status'] == 'ERROR']
    if errors:
        lines += ['## Trial errors', ''] + [f'- {t["system"]} `{t["clip_id"]}`: {t["error"]}' for t in errors[:20]]
        if len(errors) > 20:
            lines.append(f'- … {len(errors) - 20} more in `trials.csv`')
        lines.append('')
    path = run_dir / 'tables.md'
    path.write_text('\n'.join(lines))
    return path


def _rate(s: dict, prefix: str) -> str:
    n = s.get(f'{prefix}_n')
    if not n:
        return '—'
    return (f'{s[f"{prefix}_k"]}/{n} = {s[f"{prefix}_acc"] * 100:.0f}% '
            f'[{s[f"{prefix}_lo"] * 100:.0f}–{s[f"{prefix}_hi"] * 100:.0f}]')


def _count(k, n) -> str:
    return '—' if not n else f'{k}/{n}'


def _false_stops(s: dict) -> str:
    if not s['noncommand_minutes']:
        return '—'
    return f'{s["false_stops"]} in {s["noncommand_minutes"]:.2f} min = {s["false_stops_per_min"]:.1f}/min'


def _ms(value, n) -> str:
    return '—' if value is None or not n else f'{value:.0f}'


def _pair(s: dict, name: str) -> str:
    n = s[f'{name}_n']
    if not n:
        return '—'
    p95 = f'{s[f"{name}_p95"]:.0f}' if n >= 20 else 'n<20'
    return f'{s[f"{name}_p50"]:.0f} / {p95} (n={n})'


def _plain(value, n, pct: bool = False) -> str:
    if value is None or not n:
        return '—'
    return f'{value * 100:.1f}% (n={n})' if pct else f'{value:.3f} (n={n})'


# --- environment -----------------------------------------------------------------------------------

def _git() -> dict[str, Any]:
    def run(*args):
        try:
            return subprocess.run(['git', *args], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ''
    return {'commit': run('rev-parse', 'HEAD') or None, 'branch': run('rev-parse', '--abbrev-ref', 'HEAD') or None,
            'dirty': bool(run('status', '--porcelain', '--untracked-files=no'))}


def _hardware() -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    if sys.platform == 'darwin':
        try:
            cpu = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'], capture_output=True,
                                 text=True, timeout=5).stdout.strip() or cpu
        except (OSError, subprocess.SubprocessError):
            pass
    ram_gb = None
    try:
        ram_gb = round(os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') / 2**30, 1)
    except (ValueError, OSError, AttributeError):
        pass
    gpu = None
    torch = sys.modules.get('torch')
    try:
        if torch is not None and torch.cuda.is_available():
            gpu = torch.cuda.get_device_name(0)
    except Exception:  # noqa: BLE001
        pass
    summary = f'{cpu}, {os.cpu_count()} cores, {ram_gb} GB RAM' + (f', GPU {gpu}' if gpu else ', no CUDA GPU seen')
    return {'platform': platform.platform(), 'cpu': cpu, 'cores': os.cpu_count(), 'ram_gb': ram_gb,
            'gpu': gpu, 'summary': summary}


def _packages() -> dict[str, str]:
    found = {}
    for name in PACKAGES:
        try:
            found[name] = importlib_metadata.version(name)
        except importlib_metadata.PackageNotFoundError:
            pass
    return found


def _relative(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return Path(path).name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Regenerate tables.md of a run from its CSV files.')
    parser.add_argument('run_dir', type=Path)
    args = parser.parse_args(argv)
    print(write_tables(args.run_dir).read_text())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
