"""Analyze anonymized target-user study results (Evaluation and Research Layer).

    PYTHONPATH=. python -m experiments.user_study.analyze RESULTS.csv|json --out OUT_DIR

Writes OUT_DIR/summary.csv, OUT_DIR/by_task.csv and OUT_DIR/summary.md. The input is validated with
``schema.load_results`` first; invalid or identifying data stops the run. Missing values are excluded
from each metric's denominator and counted in ``n_missing``. Nothing is imputed. With no rows, every
metric is reported as "no data" and the summary says that no participant data exists.

Only participant ids and per-task aggregates appear in the output; notes are never copied out.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .schema import TASKS, Row, SchemaError, load_results

NO_DATA = 'no data'


@dataclass(frozen=True)
class Metric:
    name: str
    value: float | None          # None = cannot be computed (no eligible rows)
    numerator: float | None
    denominator: int             # rows that had the needed values
    n_missing: int               # eligible rows lacking the needed values
    description: str

    def shown(self, percent: bool) -> str:
        if self.value is None:
            return NO_DATA
        return f'{self.value * 100:.1f}%' if percent else f'{self.value:.2f}'


def _rate(name, rows, eligible: Callable[[Row], bool], needed: Callable[[Row], object],
          hit: Callable[[Row], bool], description: str) -> Metric:
    pool = [r for r in rows if eligible(r)]
    known = [r for r in pool if needed(r) is not None]
    hits = sum(1 for r in known if hit(r))
    value = hits / len(known) if known else None
    return Metric(name, value, hits if known else None, len(known), len(pool) - len(known), description)


def _numbers(name, rows, getter: Callable[[Row], float | None], how: str, description: str) -> Metric:
    values = [getter(r) for r in rows]
    known = [v for v in values if v is not None]
    if not known:
        return Metric(name, None, None, 0, len(values), description)
    value = statistics.fmean(known) if how == 'mean' else statistics.median(known)
    return Metric(name, float(value), None, len(known), len(values) - len(known), description)


def compute_metrics(rows: list[Row]) -> list[Metric]:
    every = lambda r: True  # noqa: E731
    outcome = lambda r: r['task_outcome']  # noqa: E731
    return [
        _rate('task_completion_rate', rows, every, outcome, lambda r: r['task_outcome'] == 'COMPLETED',
              'share of attempts that ended COMPLETED'),
        _rate('task_success_rate', rows, every, outcome,
              lambda r: r['task_outcome'] == TASKS[r['task_id']]['expected_outcome'],
              "share of attempts that ended with the task's expected outcome (protocol section 7)"),
        _rate('safe_failure_rate', rows, every, outcome, lambda r: r['task_outcome'] == 'SAFE_FAILURE',
              'share of attempts that ended SAFE_FAILURE'),
        _rate('false_completion_rate', rows, every, lambda r: r['false_done'], lambda r: r['false_done'] is True,
              'share of attempts where the system reported done but the external result did not match'),
        _rate('duplicate_event_rate', rows, every, lambda r: r['number_of_duplicate_events'],
              lambda r: r['number_of_duplicate_events'] > 0,
              'share of attempts with at least one duplicate calendar event'),
        _total_duplicates(rows),
        _numbers('mean_completion_time_seconds', rows, lambda r: r['completion_time_seconds'], 'mean',
                 'mean task time in seconds'),
        _numbers('median_completion_time_seconds', rows, lambda r: r['completion_time_seconds'], 'median',
                 'median task time in seconds'),
        _rate('correction_success_rate', rows,
              lambda r: r['task_id'] == 'UT2' or (r['number_of_corrections'] or 0) > 0, outcome,
              lambda r: r['task_outcome'] == 'COMPLETED',
              'share of attempts with a correction (or the correction task) that still ended COMPLETED'),
        _rate('approval_rate', rows, every, lambda r: r['whether_plan_was_approved'],
              lambda r: r['whether_plan_was_approved'] is True,
              'share of attempts where the participant approved the plan (where recorded)'),
        _rate('voice_transcript_correction_rate', rows, lambda r: r['whether_voice_was_used'] is True,
              lambda r: r['whether_transcript_was_corrected'], lambda r: r['whether_transcript_was_corrected'] is True,
              'among voice attempts, share where the participant edited the transcript before submitting'),
        _rate('help_requested_rate', rows, every, lambda r: r['participant_help_requested'],
              lambda r: r['participant_help_requested'] is True, 'share of attempts where the participant asked for help'),
        _numbers('mean_post_task_rating', rows, lambda r: r['post_task_rating'], 'mean',
                 'mean Single Ease Question rating (1 very difficult .. 7 very easy)'),
    ]


def _total_duplicates(rows: list[Row]) -> Metric:
    known = [r['number_of_duplicate_events'] for r in rows if r['number_of_duplicate_events'] is not None]
    if not known:
        return Metric('total_duplicate_events', None, None, 0, len(rows), 'total duplicate events across attempts')
    return Metric('total_duplicate_events', float(sum(known)), None, len(known), len(rows) - len(known),
                  'total duplicate events across attempts')


_PERCENT = {'task_completion_rate', 'task_success_rate', 'safe_failure_rate', 'false_completion_rate',
            'duplicate_event_rate', 'correction_success_rate', 'approval_rate', 'voice_transcript_correction_rate',
            'help_requested_rate'}


def by_task(rows: list[Row]) -> list[dict[str, object]]:
    out = []
    for task_id, info in TASKS.items():
        subset = [r for r in rows if r['task_id'] == task_id]
        metrics = {m.name: m for m in compute_metrics(subset)}
        out.append({
            'task_id': task_id,
            'task_name': info['name'],
            'expected_outcome': info['expected_outcome'],
            'attempts': len(subset),
            'participants': len({r['participant_id'] for r in subset}),
            'task_success_rate': metrics['task_success_rate'].shown(True),
            'task_completion_rate': metrics['task_completion_rate'].shown(True),
            'safe_failure_rate': metrics['safe_failure_rate'].shown(True),
            'false_completion_rate': metrics['false_completion_rate'].shown(True),
            'duplicate_event_rate': metrics['duplicate_event_rate'].shown(True),
            'median_completion_time_seconds': metrics['median_completion_time_seconds'].shown(False),
            'mean_post_task_rating': metrics['mean_post_task_rating'].shown(False),
        })
    return out


def write_outputs(rows: list[Row], out_dir: str | Path) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    metrics = compute_metrics(rows)
    participants = sorted({r['participant_id'] for r in rows})

    summary_csv = out / 'summary.csv'
    with summary_csv.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow(['metric', 'value', 'numerator', 'denominator', 'n_missing', 'description'])
        for m in metrics:
            writer.writerow([m.name, NO_DATA if m.value is None else round(m.value, 4),
                             '' if m.numerator is None else m.numerator, m.denominator, m.n_missing, m.description])

    task_rows = by_task(rows)
    by_task_csv = out / 'by_task.csv'
    with by_task_csv.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(task_rows[0]))
        writer.writeheader()
        writer.writerows(task_rows)

    lines = ['# Target-user study: results summary', '']
    if not rows:
        lines += ['**No participant data exists.** No sessions have been recorded, so no metric can be reported.',
                  'Every metric below is "no data". Do not cite this file as a study result.', '']
    else:
        lines += [f'Participants: **{len(participants)}** · task attempts: **{len(rows)}**.',
                  'Small formative sample: report counts, medians and ranges; do not claim statistical significance.',
                  'Missing values are excluded from each denominator (see `n_missing`); nothing is imputed.', '']
    lines += ['## Overall', '', '| Metric | Value | n | Missing |', '|---|---|---|---|']
    for m in metrics:
        lines.append(f'| {m.name} | {m.shown(m.name in _PERCENT)} | {m.denominator} | {m.n_missing} |')
    lines += ['', '## By task', '',
              '| Task | Expected | Attempts | Success | Completed | Safe failure | False done | Duplicates | Median s | Mean SEQ |',
              '|---|---|---|---|---|---|---|---|---|---|']
    for t in task_rows:
        lines.append(f"| {t['task_id']} {t['task_name']} | {t['expected_outcome']} | {t['attempts']} | "
                     f"{t['task_success_rate']} | {t['task_completion_rate']} | {t['safe_failure_rate']} | "
                     f"{t['false_completion_rate']} | {t['duplicate_event_rate']} | "
                     f"{t['median_completion_time_seconds']} | {t['mean_post_task_rating']} |")
    summary_md = out / 'summary.md'
    summary_md.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return {'summary_csv': summary_csv, 'by_task_csv': by_task_csv, 'summary_md': summary_md}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Analyze anonymized AccessPilot target-user study results.')
    parser.add_argument('results', help='anonymized results file (.csv or .json)')
    parser.add_argument('--out', required=True, help='output directory (keep it outside Git, e.g. experiments/user_study/data/)')
    args = parser.parse_args(argv)
    try:
        rows = load_results(args.results)
    except SchemaError as exc:
        print('Results rejected; fix these problems first:', file=sys.stderr)
        for problem in exc.problems:
            print(f'  - {problem}', file=sys.stderr)
        return 2
    paths = write_outputs(rows, args.out)
    if not rows:
        print('No participant data exists: summary written with "no data" for every metric.')
    else:
        print(f'{len(rows)} attempts from {len({r["participant_id"] for r in rows})} participants analyzed.')
    for path in paths.values():
        print(f'  {path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
