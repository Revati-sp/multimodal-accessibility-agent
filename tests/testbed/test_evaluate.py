"""Fast harness checks with the simulated form-post DOM route (no browser needed)."""
import csv

import pytest

from testbed.evaluate import EvalConfig, percentile, run_evaluation, summarize, wilson, write_outputs

pytestmark = pytest.mark.filterwarnings('ignore::DeprecationWarning')


@pytest.fixture(scope='module')
def trials():
    return run_evaluation(EvalConfig(seeds=range(3), dom='simulated', gui_miss_rate=0.0))


def _rows(trials, baseline, scenario):
    return [t for t in trials if t.baseline == baseline and t.scenario == scenario]


def test_every_baseline_gets_identical_trials(trials):
    keys = {b: sorted((t.scenario, t.seed) for t in trials if t.baseline == b) for b in 'B1 B2 B3 B4 B5'.split()}
    assert len(set(map(tuple, keys.values()))) == 1 and len(keys['B1']) == 8 * 3
    assert all(t.read_ok for t in trials)


def test_b5_never_false_done_or_duplicates(trials):
    b5 = [t for t in trials if t.baseline == 'B5']
    assert sum(t.false_done for t in b5) == 0 and sum(t.duplicate_writes for t in b5) == 0


def test_b4_reproduces_known_failures(trials):
    assert all(t.duplicate_writes == 1 for t in _rows(trials, 'B4', 'S4'))
    assert all(t.duplicate_writes == 1 for t in _rows(trials, 'B4', 'S7'))
    assert all(t.false_done for t in _rows(trials, 'B4', 'S6'))


def test_b5_succeeds_where_a_route_exists(trials):
    for scenario in ('S1', 'S2', 'S3', 'S4', 'S5', 'S7', 'S8'):
        assert all(t.true_success for t in _rows(trials, 'B5', scenario)), scenario
    assert not any(t.true_success or t.reported_done for t in _rows(trials, 'B5', 'S6'))


def test_api_only_fails_safely_when_api_down(trials):
    s2 = _rows(trials, 'B1', 'S2')
    assert all(t.routes_exhausted and not t.reported_done and t.events_total == 0 for t in s2)


def test_summary_denominators_and_outputs(trials, tmp_path):
    rows = summarize(trials)
    overall = {r['baseline']: r for r in rows if r['scenario'] == 'ALL'}
    assert all(r['n'] == 24 for r in overall.values())
    assert overall['B5']['false_done'] == 0 and overall['B4']['false_done'] >= 3
    paths = write_outputs(trials, EvalConfig(seeds=range(3), dom='simulated'), tmp_path)
    with paths['trials'].open() as fh:
        assert len(list(csv.DictReader(fh))) == len(trials)


def test_gui_mock_miss_rate_is_seeded_and_fails_before_submit():
    cfg = EvalConfig(seeds=range(5), scenarios=['S2'], baselines=['B3'], dom='simulated', gui_miss_rate=0.5)
    a, b = run_evaluation(cfg), run_evaluation(cfg)
    assert [t.true_success for t in a] == [t.true_success for t in b]  # deterministic
    assert all(t.events_total == 0 for t in a if not t.true_success)    # misses never write


def test_stats_helpers():
    lo, hi = wilson(10, 10)
    assert 0.7 < lo < 0.75 and hi == 1.0
    assert percentile([1, 2, 3, 4], 50) == 2 and percentile([1, 2, 3, 4], 95) == 4
