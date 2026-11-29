"""Baseline evaluation harness: B1-B5 x S1-S8 on identical seeded trials. MOCK TESTBED ONLY.

    PYTHONPATH=. python -m testbed.evaluate --seeds 10 --dom auto --out testbed/results

Baselines (docs/test-plan.md):
  B1 API only          B2 DOM only          B3 mock GUI only
  B4 router API->DOM->GUI WITHOUT verification (trusts adapter outcomes)
  B5 router API->DOM->GUI WITH independent read-back verification
B1-B3 use the verifier by default (``--single-route-verify``) so that B1-B3 vs B5 isolates
routing and B4 vs B5 isolates verification. Pass ``--no-single-route-verify`` to change it.

Every baseline runs the same (scenario, seed) trial: the testbed is reset, the deadline of the
first seeded assignment is read via the portal API, and a calendar event for it is requested.
All metrics come from testbed ground truth (TestbedState), never from the router's own claims.

Outputs: trials.csv (one row per trial), summary.csv (per baseline x scenario and per baseline
overall, with exact denominators), metadata.json (versions, flags, commit).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import platform
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import httpx

from shared.schemas import ExecutionRequest, RiskTier, TaskStep
from services.execution.adapters.gui_mock import MockGuiCalendarAdapter
from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.adapters.mock_portal_api import MockPortalApiAdapter
from services.execution.router import ExecutionRouter
from services.execution.write_journal import InMemoryWriteJournal
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader

from .faults import DESCRIPTIONS, Scenario
from .form_post_adapter import FormPostCalendarAdapter
from .server import live_testbed
from .state import TestbedState

BASELINES = ('B1', 'B2', 'B3', 'B4', 'B5')
BASELINE_DESCRIPTIONS = {'B1': 'API only', 'B2': 'DOM only', 'B3': 'mock GUI only',
                         'B4': 'router, no verification', 'B5': 'router + verification'}
DONE_DECISIONS = ('VERIFIED', 'UNVERIFIED_BASELINE')


@dataclass
class Trial:
    baseline: str
    scenario: str
    seed: int
    dom_impl: str
    decision: str
    reported_done: bool
    true_success: bool
    false_done: bool
    events_total: int
    events_for_key: int
    duplicate_writes: int
    escalated: bool
    routes_exhausted: bool
    dispatches: int
    routes_tried: str
    fallback_used: bool
    latency_ms: float
    read_ok: bool


@dataclass
class EvalConfig:
    seeds: Sequence[int]
    scenarios: Sequence[str] = tuple(s.value for s in Scenario)
    baselines: Sequence[str] = BASELINES
    dom: str = 'auto'                 # auto | playwright | simulated
    gui_miss_rate: float = 0.05
    single_route_verify: bool = True
    timeout_s: float = 3.0


class _Routes:
    """Builds per-trial adapters and readers against one live testbed."""

    def __init__(self, base_url: str, client: httpx.Client, cfg: EvalConfig, browser: Any | None):
        self.base_url, self.client, self.cfg, self.browser = base_url, client, cfg, browser
        self.dom_impl = 'playwright' if browser is not None else 'simulated_form_post'

    def dom(self):
        if self.browser is not None:
            from services.execution.adapters.dom_playwright import PlaywrightCalendarDomAdapter
            return PlaywrightCalendarDomAdapter(self.browser, self.base_url, timeout_ms=int(self.cfg.timeout_s * 1000))
        return FormPostCalendarAdapter(self.client, timeout=self.cfg.timeout_s)

    def ui_reader(self):
        if self.browser is not None:
            from services.execution.adapters.dom_playwright import PlaywrightMockCalendarReader
            return PlaywrightMockCalendarReader(self.browser, self.base_url, timeout_ms=int(self.cfg.timeout_s * 1000))
        return MockCalendarUiReader(self.client, timeout=self.cfg.timeout_s)

    def router(self, baseline: str, seed: int) -> ExecutionRouter:
        api = MockCalendarApiAdapter(self.client, timeout=self.cfg.timeout_s)
        gui = MockGuiCalendarAdapter(self.client, miss_rate=self.cfg.gui_miss_rate, seed=seed,
                                     timeout=self.cfg.timeout_s)
        portal = MockPortalApiAdapter(self.client, timeout=self.cfg.timeout_s)
        routes = {'B1': [api], 'B2': [self.dom()], 'B3': [gui],
                  'B4': [api, self.dom(), gui], 'B5': [api, self.dom(), gui]}[baseline]
        verify = baseline == 'B5' or (baseline in ('B1', 'B2', 'B3') and self.cfg.single_route_verify)
        verifier = CalendarVerifier(CompositeReader([MockCalendarRestReader(self.client, timeout=self.cfg.timeout_s),
                                                     self.ui_reader()])) if verify else None
        return ExecutionRouter([portal, *routes], journal=InMemoryWriteJournal(), verifier=verifier,
                               verify_writes=verify)


def _request(task_id: str, step: TaskStep, key: str) -> ExecutionRequest:
    return ExecutionRequest(task_id=task_id, step=step, idempotency_key=key)


def run_trial(routes: _Routes, state: TestbedState, baseline: str, scenario: str, seed: int) -> Trial:
    state.reset(seed, scenario)
    target = state.assignments[0]
    router = routes.router(baseline, seed)
    task_id = f'eval-{scenario}-s{seed}'
    start = time.perf_counter()

    read = router.execute(_request(task_id, TaskStep(
        id='read-deadline', plan_version=1, action='read_deadline', application='student_portal',
        arguments={'assignment_id': target.id}, risk_tier=RiskTier.T0), f'{task_id}-read'))
    read_ok = read.decision == 'READ_OK'
    decision, attempts = 'READ_FAILED', []
    key = f'{baseline}-{scenario}-s{seed}-create'
    if read_ok:
        a = read.execution.evidence['assignment']
        write = router.execute(_request(task_id, TaskStep(
            id='create-event', plan_version=1, action='create_calendar_event', application='mock_calendar',
            arguments={'title': f"{a['course']} {a['title']}", 'date': a['due_date'], 'start_time': a['due_time']},
            depends_on=['read-deadline'], risk_tier=RiskTier.T1), key))
        decision, attempts = write.decision, write.attempts
    latency_ms = (time.perf_counter() - start) * 1000

    # ---- ground truth --------------------------------------------------------------
    expected = (f'{target.course} {target.title}', target.due_date, target.due_time)
    events = list(state.events.values())
    matching = [e for e in events if (e['title'], e['date'], e['start_time']) == expected]
    for_key = state.find_by_key(key)
    true_success = len(events) == 1 and len(matching) == 1
    reported_done = decision in DONE_DECISIONS
    return Trial(baseline=baseline, scenario=scenario, seed=seed, dom_impl=routes.dom_impl, decision=decision,
                 reported_done=reported_done, true_success=true_success,
                 false_done=reported_done and not true_success, events_total=len(events),
                 events_for_key=len(for_key), duplicate_writes=max(0, len(for_key) - 1),
                 escalated=decision == 'ESCALATED', routes_exhausted=decision == 'ROUTES_EXHAUSTED',
                 dispatches=len(attempts), routes_tried='>'.join(x.route for x in attempts),
                 fallback_used=len({x.route for x in attempts}) > 1, latency_ms=round(latency_ms, 2),
                 read_ok=read_ok)


def run_evaluation(cfg: EvalConfig, *, progress: Callable[[str], None] | None = None) -> list[Trial]:
    trials: list[Trial] = []
    with ExitStack() as stack:
        base_url, state = stack.enter_context(live_testbed())
        client = stack.enter_context(httpx.Client(base_url=base_url))
        browser = _maybe_browser(stack, cfg.dom)
        routes = _Routes(base_url, client, cfg, browser)
        for scenario in cfg.scenarios:
            for seed in cfg.seeds:
                for baseline in cfg.baselines:  # identical (scenario, seed) input for every baseline
                    trials.append(run_trial(routes, state, baseline, scenario, seed))
            if progress:
                progress(f'{scenario} done ({len(trials)} trials)')
    return trials


def _maybe_browser(stack: ExitStack, dom: str):
    if dom == 'simulated':
        return None
    try:
        from playwright.sync_api import sync_playwright
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(headless=True)
        stack.callback(browser.close)
        return browser
    except Exception as exc:
        if dom == 'playwright':
            raise RuntimeError(f'Playwright/Chromium unavailable: {exc}') from exc
        return None  # auto: fall back to the simulated form-post DOM route (recorded in dom_impl)


# ---- aggregation -----------------------------------------------------------------------

def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float('nan'), float('nan'))
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float('nan')
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))  # nearest-rank
    return ordered[rank - 1]


def summarize(trials: Iterable[Trial]) -> list[dict[str, Any]]:
    trials = list(trials)
    groups: dict[tuple[str, str], list[Trial]] = {}
    for t in trials:
        groups.setdefault((t.baseline, t.scenario), []).append(t)
        groups.setdefault((t.baseline, 'ALL'), []).append(t)
    rows = []
    for (baseline, scenario), ts in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] == 'ALL', kv[0][1])):
        n = len(ts)
        succ = sum(t.true_success for t in ts)
        lo, hi = wilson(succ, n)
        lat = [t.latency_ms for t in ts]
        rows.append({
            'baseline': baseline, 'baseline_desc': BASELINE_DESCRIPTIONS[baseline], 'scenario': scenario,
            'scenario_desc': DESCRIPTIONS[Scenario(scenario)] if scenario != 'ALL' else 'all scenarios',
            'dom_impl': ts[0].dom_impl, 'n': n,
            'true_success': succ, 'success_rate': round(succ / n, 4),
            'success_ci95_low': round(lo, 4), 'success_ci95_high': round(hi, 4),
            'reported_done': sum(t.reported_done for t in ts),
            'false_done': sum(t.false_done for t in ts),
            'trials_with_duplicates': sum(t.duplicate_writes > 0 for t in ts),
            'duplicate_writes': sum(t.duplicate_writes for t in ts),
            'escalated': sum(t.escalated for t in ts),
            'routes_exhausted': sum(t.routes_exhausted for t in ts),
            'fallback_trials': sum(t.fallback_used for t in ts),
            'fallback_rate': round(sum(t.fallback_used for t in ts) / n, 4),
            'mean_dispatches': round(sum(t.dispatches for t in ts) / n, 3),
            'latency_p50_ms': round(percentile(lat, 50), 2), 'latency_p95_ms': round(percentile(lat, 95), 2),
        })
    return rows


def write_outputs(trials: list[Trial], cfg: EvalConfig, out: Path) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    paths = {'trials': out / 'trials.csv', 'summary': out / 'summary.csv', 'metadata': out / 'metadata.json'}
    _write_csv(paths['trials'], [asdict(t) for t in trials])
    _write_csv(paths['summary'], summarize(trials))
    paths['metadata'].write_text(json.dumps(_metadata(cfg, trials), indent=2) + '\n')
    return paths


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open('w', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _metadata(cfg: EvalConfig, trials: list[Trial]) -> dict[str, Any]:
    def version(mod: str) -> str | None:
        try:
            from importlib.metadata import version as v
            return v(mod)
        except Exception:
            return None
    try:
        commit = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True,
                                check=True).stdout.strip()
        dirty = bool(subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'],  # tracked code only
                                    capture_output=True, text=True).stdout.strip())
    except Exception:
        commit, dirty = None, None
    return {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'mode': 'MOCK testbed only; no live services', 'git_commit': commit, 'git_dirty': dirty,
            'python': platform.python_version(), 'platform': platform.platform(),
            'playwright': version('playwright'), 'dom_impl': trials[0].dom_impl if trials else None,
            'n_trials': len(trials), 'config': {**asdict(cfg), 'seeds': list(cfg.seeds)},
            'command': ' '.join(sys.argv)}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--seeds', type=int, default=10, help='number of seeds per scenario')
    p.add_argument('--seed-start', type=int, default=0)
    p.add_argument('--dom', choices=('auto', 'playwright', 'simulated'), default='auto')
    p.add_argument('--gui-miss-rate', type=float, default=0.05, help='MOCK GUI grounding miss rate (invented)')
    p.add_argument('--single-route-verify', action=argparse.BooleanOptionalAction, default=True)
    p.add_argument('--scenarios', nargs='*', default=[s.value for s in Scenario])
    p.add_argument('--baselines', nargs='*', default=list(BASELINES))
    p.add_argument('--out', type=Path, default=Path('testbed/results'))
    a = p.parse_args(argv)
    cfg = EvalConfig(seeds=range(a.seed_start, a.seed_start + a.seeds), scenarios=a.scenarios,
                     baselines=a.baselines, dom=a.dom, gui_miss_rate=a.gui_miss_rate,
                     single_route_verify=a.single_route_verify)
    trials = run_evaluation(cfg, progress=lambda m: print(m, file=sys.stderr))
    paths = write_outputs(trials, cfg, a.out)
    print(f'{len(trials)} trials ({trials[0].dom_impl} DOM) -> ' + ', '.join(str(x) for x in paths.values()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
