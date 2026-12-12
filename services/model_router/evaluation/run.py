"""Run the model-selection experiment and write trials.csv, summary.csv and metadata.json.

  PYTHONPATH=. python -m services.model_router.evaluation.run --env-file infra/.env \
      --providers rules,ollama,gemini,groq --reps 3 --hardware "Apple M5 Pro, 24 GB"

Provider configuration (from the environment or --env-file; values are never printed or saved):
  ollama  LOCAL_MODEL (e.g. gemma4:e4b), optional OLLAMA_BASE_URL, OLLAMA_THINK
  gemini  GEMINI_API_KEY, GEMINI_MODEL (copy the exact id from AI Studio), optional GEMINI_BASE_URL
  groq    GROQ_API_KEY, GROQ_MODEL (copy the exact id from the Groq console), optional GROQ_BASE_URL
  rules   no configuration: the deterministic intent rules (intent task only, 1 repetition)

The corpus is SYNTHETIC and sent with privacy='public' on purpose. Never add real user data to it.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from services.model_router.providers import OllamaProvider, OpenAICompatibleProvider
from services.model_router.router import InferenceFailed, ModelRouter

from . import tasks

DEFAULT_BASE_URLS = {
    'gemini': 'https://generativelanguage.googleapis.com/v1beta/openai',   # Google "OpenAI compatibility" docs
    'groq': 'https://api.groq.com/openai/v1',                              # Groq API reference
}
RATE_LIMIT_BACKOFF_S = (10, 20, 40)
# Infrastructure problems, not model answers: wait and retry, and count them separately.
TRANSIENT_CODES = frozenset({'rate_limited', 'connection_failed', 'http_502', 'http_503', 'http_504'})
TRIAL_FIELDS = ['provider', 'model_id', 'task', 'item_id', 'rep', 'outcome', 'attempts', 'valid_first_attempt',
                'valid_schema', 'valid_task_output', 'correct', 'predicted', 'gold', 'reason', 'latency_ms',
                'first_attempt_latency_ms', 'input_tokens', 'output_tokens', 'enforcement', 'error_code',
                'rate_limit_waits']


class ConfigError(RuntimeError):
    pass


def load_env_file(path: str | None) -> None:
    """KEY=VALUE lines; existing environment variables win. Values are never echoed."""
    if not path:
        return
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _need(*names: str) -> dict[str, str]:
    missing = [n for n in names if not os.getenv(n, '').strip()]
    if missing:
        raise ConfigError(f'missing setting(s): {", ".join(missing)}')
    return {n: os.environ[n].strip() for n in names}


def build_provider(name: str) -> Any:
    if name == 'rules':
        return RulesProvider()
    if name == 'ollama':
        cfg = _need('LOCAL_MODEL')
        think = {'0': False, 'false': False, '1': True, 'true': True}.get(os.getenv('OLLAMA_THINK', '').lower())
        return OllamaProvider(cfg['LOCAL_MODEL'], os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'), think=think)
    if name in ('gemini', 'groq'):
        prefix = name.upper()
        cfg = _need(f'{prefix}_API_KEY', f'{prefix}_MODEL')
        return OpenAICompatibleProvider(cfg[f'{prefix}_MODEL'], os.getenv(f'{prefix}_BASE_URL', DEFAULT_BASE_URLS[name]),
                                        cfg[f'{prefix}_API_KEY'], name=name,
                                        strict=os.getenv(f'{prefix}_STRICT', '1') != '0')
    raise ConfigError(f'unknown provider {name!r}')


class RulesProvider:
    """Baseline: the keyword intent rules (services/speech_intent), scored on the same intent items. Not a model."""

    name, location, model_id = 'rules', 'local', 'speech_intent.parse_text'

    def classify(self, item: tasks.Item) -> str:
        from services.speech_intent.intent import parse_text
        active = 'Active task: yes' in item.prompt
        return parse_text(item.text, active_task_id='t' if active else None).kind


@dataclass
class Trial:
    values: dict[str, Any] = field(default_factory=dict)


def run_trial(router: ModelRouter, item: tasks.Item, *, timeout_s: float,
              sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    waits = 0
    while True:
        try:
            result = router.infer(item.task, item.prompt, item.schema, 'public', timeout_s=timeout_s,
                                  system=item.system, max_output_tokens=1024)
            records, parsed, outcome = result.records, result.parsed, 'ok'
            break
        except InferenceFailed as exc:
            records, parsed, outcome = exc.records, None, exc.records[-1].outcome if exc.records else 'error'
            if records and records[-1].error_code in TRANSIENT_CODES and waits < len(RATE_LIMIT_BACKOFF_S):
                sleep(RATE_LIMIT_BACKOFF_S[waits])          # rate limit / network / overload: wait, retry
                waits += 1
                continue
            break
    last = records[-1] if records else None
    row: dict[str, Any] = {
        'outcome': outcome, 'attempts': len(records),
        'valid_first_attempt': bool(records) and records[0].outcome == 'ok',
        'valid_schema': parsed is not None,
        'latency_ms': round(sum(r.latency_ms for r in records), 2),
        'first_attempt_latency_ms': records[0].latency_ms if records else None,
        'input_tokens': sum(r.input_tokens or 0 for r in records) if records else None,
        'output_tokens': sum(r.output_tokens or 0 for r in records) if records else None,
        'enforcement': last.enforcement if last else None, 'error_code': last.error_code if last else None,
        'model_id': last.model_id if last else None, 'rate_limit_waits': waits,
    }
    score = (tasks.score_intent if item.task == 'intent' else tasks.score_plan)(parsed, item.gold) if parsed is not None \
        else {'valid_task_output': False, 'correct': False, 'predicted': None, 'reason': outcome}
    row.update(score)
    return row


def run_rules(provider: RulesProvider, item: tasks.Item) -> dict[str, Any]:
    started = time.perf_counter()
    label = provider.classify(item)
    score = tasks.score_intent({'label': label}, item.gold)
    return {'outcome': 'ok', 'attempts': 1, 'valid_first_attempt': True, 'valid_schema': True,
            'latency_ms': round((time.perf_counter() - started) * 1000, 3), 'first_attempt_latency_ms': None,
            'input_tokens': None, 'output_tokens': None, 'enforcement': 'n/a', 'error_code': None,
            'model_id': provider.model_id, 'rate_limit_waits': 0, **score}


def run_experiment(providers: dict[str, Any], items: list[tasks.Item], *, reps: int, out_dir: Path,
                   delays: dict[str, float] | None = None, timeout_s: float = 60.0, hardware: str = '',
                   sleep: Callable[[float], None] = time.sleep, progress: Callable[[str], None] = print) -> Path:
    run_dir = out_dir / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_dir.mkdir(parents=True, exist_ok=False)
    trials: list[dict[str, Any]] = []
    for name, provider in providers.items():
        delay = (delays or {}).get(name, 0.0)
        router = None if isinstance(provider, RulesProvider) else ModelRouter([provider])
        task_items = [i for i in items if i.task == 'intent'] if router is None else items
        provider_reps = 1 if router is None else reps
        for rep in range(1, provider_reps + 1):
            for n, item in enumerate(task_items, 1):
                row = run_rules(provider, item) if router is None else run_trial(router, item, timeout_s=timeout_s, sleep=sleep)
                row.update(provider=name, task=item.task, item_id=item.id, rep=rep,
                           gold=json.dumps(item.gold), predicted=json.dumps(row.get('predicted')))
                trials.append(row)
                progress(f'{name} rep {rep}/{provider_reps} item {n}/{len(task_items)} {item.id}: '
                         f'{"correct" if row["correct"] else row.get("reason") or "wrong"}')
                if delay and router is not None:
                    sleep(delay)
    _write_csv(run_dir / 'trials.csv', TRIAL_FIELDS, trials)
    summary = summarize(trials)
    _write_csv(run_dir / 'summary.csv', list(summary[0].keys()) if summary else [], summary)
    (run_dir / 'metadata.json').write_text(json.dumps(metadata(providers, trials, reps, hardware, timeout_s), indent=2))
    return run_dir


# ---- statistics ---------------------------------------------------------------------------------
def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n == 0:
        return None, None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(centre - half, 4), round(centre + half, 4)


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 2)


def summarize(trials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in trials:
        groups.setdefault((t['provider'], t['task']), []).append(t)
    rows = []
    for (provider, task), ts in sorted(groups.items()):
        n = len(ts)
        correct = sum(1 for t in ts if t['correct'])
        lat = [t['latency_ms'] for t in ts if t['outcome'] == 'ok' and t['latency_ms'] is not None]
        lo, hi = wilson(correct, n)
        failures: dict[str, int] = {}
        for t in ts:
            if t['outcome'] != 'ok':
                failures[t['outcome']] = failures.get(t['outcome'], 0) + 1
        # Per item: with temperature 0, repetitions are often identical, so trials are NOT independent
        # evidence. An item counts as correct if it was correct in a majority of its repetitions.
        per_item: dict[str, list[bool]] = {}
        for t in ts:
            per_item.setdefault(t['item_id'], []).append(bool(t['correct']))
        n_items = len(per_item)
        items_correct = sum(1 for v in per_item.values() if sum(v) * 2 > len(v))
        items_consistent = sum(1 for v in per_item.values() if len(set(v)) == 1)
        item_lo, item_hi = wilson(items_correct, n_items)
        rows.append({
            'provider': provider, 'task': task, 'model_id': ts[-1]['model_id'], 'n_trials': n,
            'n_items': n_items, 'item_correct_rate': round(items_correct / n_items, 4) if n_items else None,
            'item_correct_ci95_low': item_lo, 'item_correct_ci95_high': item_hi,
            'items_consistent_across_reps': items_consistent,
            'valid_first_attempt_rate': round(sum(1 for t in ts if t['valid_first_attempt']) / n, 4),
            'valid_schema_rate': round(sum(1 for t in ts if t['valid_schema']) / n, 4),
            'valid_task_output_rate': round(sum(1 for t in ts if t['valid_task_output']) / n, 4),
            'trial_correct_rate': round(correct / n, 4), 'trial_ci95_low': lo, 'trial_ci95_high': hi,
            'latency_p50_ms': percentile(lat, 0.5), 'latency_p95_ms': percentile(lat, 0.95),
            'mean_input_tokens': round(statistics.mean([t['input_tokens'] for t in ts if t['input_tokens']]), 1)
            if any(t['input_tokens'] for t in ts) else None,
            'mean_output_tokens': round(statistics.mean([t['output_tokens'] for t in ts if t['output_tokens']]), 1)
            if any(t['output_tokens'] for t in ts) else None,
            'enforcement': ','.join(sorted({str(t['enforcement']) for t in ts if t['enforcement']})),
            'failures': json.dumps(failures, sort_keys=True), 'rate_limit_waits': sum(t['rate_limit_waits'] for t in ts),
        })
    return rows


def _write_csv(path: Path, fields: list[str], rows: list[dict[str, Any]]) -> None:
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def _git_commit() -> str | None:
    try:
        return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True,
                              timeout=5, check=True).stdout.strip()
    except Exception:
        return None


def metadata(providers: dict[str, Any], trials: list[dict[str, Any]], reps: int, hardware: str,
             timeout_s: float) -> dict[str, Any]:
    reported: dict[str, set[str]] = {}
    for t in trials:
        if t['model_id']:
            reported.setdefault(t['provider'], set()).add(t['model_id'])
    return {
        'run_at_utc': datetime.now(timezone.utc).isoformat(), 'git_commit': _git_commit(),
        'corpus_version': 'v1', 'corpus_sha256': tasks.corpus_hash(), 'prompt_template_sha256': tasks.template_hash(),
        'repetitions': reps, 'temperature': 0, 'timeout_s': timeout_s, 'privacy': 'public (synthetic corpus)',
        'hardware': hardware or None, 'python': platform.python_version(), 'machine': platform.machine(),
        'providers': {name: {'location': p.location, 'configured_model': p.model_id,
                             'reported_model_ids': sorted(reported.get(name, set())),
                             'base_url_host': _host(getattr(p, 'base_url', None))} for name, p in providers.items()},
        'note': 'Synthetic corpus v1 (draft; gold labels pending review by the Planning and Orchestration Layer). Not a production benchmark.',
    }


def _host(url: str | None) -> str | None:
    if not url:
        return None
    from urllib.parse import urlsplit
    return urlsplit(url).hostname


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--providers', default='rules,ollama')
    parser.add_argument('--tasks', default='intent,plan')
    parser.add_argument('--reps', type=int, default=3)
    parser.add_argument('--env-file')
    parser.add_argument('--out', default='services/model_router/evaluation/results')
    parser.add_argument('--cloud-delay', type=float, default=4.0, help='seconds between cloud calls (free-tier limits)')
    parser.add_argument('--timeout', type=float, default=60.0)
    parser.add_argument('--hardware', default='')
    parser.add_argument('--limit', type=int, default=0, help='first N items per task (quick trial run)')
    args = parser.parse_args(argv)
    load_env_file(args.env_file)
    try:
        providers = {name: build_provider(name) for name in args.providers.split(',') if name}
    except ConfigError as exc:
        print(f'configuration error: {exc}', file=sys.stderr)
        return 2
    wanted = set(args.tasks.split(','))
    items = [i for i in tasks.load_corpus() if i.task in wanted]
    if args.limit:
        items = [i for t in sorted(wanted) for i in [x for x in items if x.task == t][:args.limit]]
    delays = {name: args.cloud_delay for name, p in providers.items() if p.location == 'cloud'}
    run_dir = run_experiment(providers, items, reps=args.reps, out_dir=Path(args.out), delays=delays,
                             timeout_s=args.timeout, hardware=args.hardware)
    print(f'\nresults: {run_dir}')
    with (run_dir / 'summary.csv').open() as f:
        print(f.read())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
