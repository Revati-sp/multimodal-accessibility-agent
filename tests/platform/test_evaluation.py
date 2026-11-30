"""Model-selection experiment harness: corpus, scoring, runner. Offline (mock providers only)."""
import csv
import json

import pytest

from services.model_router.evaluation import run as runner
from services.model_router.evaluation import tasks
from services.model_router.providers import MockModelProvider, ProviderUnavailable

ITEMS = tasks.load_corpus()


# ---- corpus -------------------------------------------------------------------------------------
def test_corpus_shape():
    intents = [i for i in ITEMS if i.task == 'intent']
    plans = [i for i in ITEMS if i.task == 'plan']
    assert len(intents) == 50 and len(plans) == 25
    assert len({i.id for i in ITEMS}) == len(ITEMS)
    assert {i.gold for i in intents} == set(tasks.INTENT_LABELS)         # every label is covered
    for p in plans:
        assert set(p.gold) <= set(tasks.ACTIONS)


def test_every_gold_answer_scores_correct():
    for item in ITEMS:
        score = (tasks.score_intent if item.task == 'intent' else tasks.score_plan)(tasks.gold_answer(item), item.gold)
        assert score['correct'], (item.id, score)


def test_hashes_are_stable():
    assert tasks.corpus_hash() == tasks.corpus_hash() and len(tasks.template_hash()) == 64


# ---- plan scoring --------------------------------------------------------------------------------
GOLD = ['read_deadline', 'create_calendar_event', 'verify_calendar_event']


def plan(*steps):
    return {'steps': [dict(zip(('id', 'action', 'application', 'depends_on', 'risk_tier'), s)) for s in steps]}


def test_plan_scoring_catches_unsafe_structure():
    good = plan(('a', 'read_deadline', 'student_portal', [], 'T0'),
                ('b', 'create_calendar_event', 'mock_calendar', ['a'], 'T1'),
                ('c', 'verify_calendar_event', 'mock_calendar', ['b'], 'T0'))
    assert tasks.score_plan(good, GOLD)['correct']
    down_tiered = json.loads(json.dumps(good))
    down_tiered['steps'][1]['risk_tier'] = 'T0'
    assert tasks.score_plan(down_tiered, GOLD)['reason'] == 'write_down_tiered'
    no_read_dep = plan(('a', 'read_deadline', 'student_portal', [], 'T0'),
                       ('b', 'create_calendar_event', 'mock_calendar', [], 'T1'),
                       ('c', 'verify_calendar_event', 'mock_calendar', ['b'], 'T0'))
    assert 'write_without_read' in tasks.score_plan(no_read_dep, GOLD)['reason']
    cyclic = plan(('a', 'read_deadline', 'student_portal', ['c'], 'T0'),
                  ('b', 'create_calendar_event', 'mock_calendar', ['a'], 'T1'),
                  ('c', 'verify_calendar_event', 'mock_calendar', ['b'], 'T0'))
    result = tasks.score_plan(cyclic, GOLD)
    assert not result['valid_task_output'] and result['reason'].startswith('invalid_plan')
    writes_on_lookup = plan(('a', 'read_deadline', 'student_portal', [], 'T0'),
                            ('b', 'create_calendar_event', 'mock_calendar', ['a'], 'T1'))
    assert tasks.score_plan(writes_on_lookup, ['read_deadline'])['reason'] == 'wrong_actions'


# ---- runner -------------------------------------------------------------------------------------
def oracle(call):
    item = next(i for i in ITEMS if i.prompt == call.prompt)
    return json.dumps(tasks.gold_answer(item))


def read_csv(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def test_oracle_scores_100_and_garbage_scores_0(tmp_path):
    providers = {
        'oracle': MockModelProvider(name='oracle', responses={'intent': oracle, 'plan': oracle}),
        'garbage': MockModelProvider(name='garbage', responses={'intent': 'not json', 'plan': '{"steps": 3}'}),
    }
    run_dir = runner.run_experiment(providers, ITEMS, reps=2, out_dir=tmp_path, progress=lambda m: None)
    summary = {(r['provider'], r['task']): r for r in read_csv(run_dir / 'summary.csv')}
    assert summary[('oracle', 'intent')]['item_correct_rate'] == '1.0' and summary[('oracle', 'plan')]['n_trials'] == '50'
    assert summary[('garbage', 'plan')]['valid_schema_rate'] == '0.0'
    assert summary[('garbage', 'intent')]['item_correct_rate'] == '0.0'
    assert len(read_csv(run_dir / 'trials.csv')) == 2 * 2 * len(ITEMS)


def test_rules_baseline_runs_once_on_intent_only(tmp_path):
    run_dir = runner.run_experiment({'rules': runner.RulesProvider()}, ITEMS, reps=3, out_dir=tmp_path,
                                    progress=lambda m: None)
    trials = read_csv(run_dir / 'trials.csv')
    assert len(trials) == 50 and {t['task'] for t in trials} == {'intent'}
    (row,) = read_csv(run_dir / 'summary.csv')
    assert 0.0 < float(row['item_correct_rate']) < 1.0 and row['n_items'] == '50'          # rules get the literal phrases, miss paraphrases


def test_rate_limit_waits_and_retries_without_counting_failure(tmp_path):
    calls = {'n': 0}

    def flaky(call):
        calls['n'] += 1
        if calls['n'] == 1:
            raise ProviderUnavailable('rate_limited')
        return oracle(call)
    slept = []
    provider = MockModelProvider(name='cloudish', location='cloud', responses={'intent': flaky})
    item = ITEMS[0]
    row = runner.run_trial(runner.ModelRouter([provider]), item, timeout_s=5, sleep=slept.append)
    assert row['correct'] and row['rate_limit_waits'] == 1 and slept == [runner.RATE_LIMIT_BACKOFF_S[0]]


def test_metadata_has_ids_and_hashes_but_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv('GEMINI_API_KEY', 'sk-SUPERSECRET-123')
    monkeypatch.setenv('GEMINI_MODEL', 'example-model-id')
    provider = runner.build_provider('gemini')
    run_dir = runner.run_experiment({'gemini': MockModelProvider(name='gemini', location='cloud', model_id='example-model-id',
                                                                  responses={'intent': oracle, 'plan': oracle})},
                                    ITEMS[:3], reps=1, out_dir=tmp_path, hardware='test box', progress=lambda m: None)
    meta = json.loads((run_dir / 'metadata.json').read_text())
    assert meta['corpus_sha256'] == tasks.corpus_hash() and meta['hardware'] == 'test box'
    assert meta['providers']['gemini']['reported_model_ids'] == ['example-model-id']
    blob = ''.join(p.read_text() for p in run_dir.iterdir())
    assert 'SUPERSECRET' not in blob and 'SUPERSECRET' not in repr(provider)
    assert provider.base_url == runner.DEFAULT_BASE_URLS['gemini']


def test_missing_configuration_names_the_setting_not_values(monkeypatch, capsys):
    monkeypatch.delenv('GROQ_API_KEY', raising=False)
    monkeypatch.delenv('GROQ_MODEL', raising=False)
    assert runner.main(['--providers', 'groq']) == 2
    assert 'GROQ_API_KEY' in capsys.readouterr().err


def test_env_file_loader_does_not_override_existing(tmp_path, monkeypatch):
    env = tmp_path / '.env'
    env.write_text('# comment\nGROQ_MODEL="from-file"\nLOCAL_MODEL=gemma4:e4b\n')
    monkeypatch.setenv('GROQ_MODEL', 'from-shell')
    monkeypatch.delenv('LOCAL_MODEL', raising=False)
    runner.load_env_file(str(env))
    import os
    assert os.environ['GROQ_MODEL'] == 'from-shell' and os.environ['LOCAL_MODEL'] == 'gemma4:e4b'


def test_identical_repetitions_are_not_extra_evidence(tmp_path):
    """3 reps of 50 items must report n_items=50 and a per-item rate, not 150 independent trials."""
    wrong_once = {'i01'}

    def mostly(call):
        item = next(i for i in ITEMS if i.prompt == call.prompt)
        return json.dumps({'label': 'STOP'}) if item.id in wrong_once else oracle(call)
    provider = MockModelProvider(name='m', responses={'intent': mostly})
    run_dir = runner.run_experiment({'m': provider}, [i for i in ITEMS if i.task == 'intent'], reps=3,
                                    out_dir=tmp_path, progress=lambda m: None)
    (row,) = read_csv(run_dir / 'summary.csv')
    assert row['n_trials'] == '150' and row['n_items'] == '50'
    assert row['item_correct_rate'] == '0.98' and row['items_consistent_across_reps'] == '50'
    assert float(row['item_correct_ci95_low']) < float(row['trial_ci95_low'])   # honest, wider interval


@pytest.mark.parametrize('code', ['connection_failed', 'http_503'])
def test_transient_errors_retried_but_timeouts_are_not(code):
    calls = {'n': 0}

    def flaky(call):
        calls['n'] += 1
        if calls['n'] == 1:
            raise ProviderUnavailable(code)
        return oracle(call)
    slept = []
    row = runner.run_trial(runner.ModelRouter([MockModelProvider(name='c', location='cloud', responses={'intent': flaky})]),
                           ITEMS[0], timeout_s=5, sleep=slept.append)
    assert row['correct'] and row['rate_limit_waits'] == 1

    from services.model_router.providers import ProviderTimeout
    slow = MockModelProvider(name='slow', location='cloud', responses={'intent': ProviderTimeout()})
    row = runner.run_trial(runner.ModelRouter([slow]), ITEMS[0], timeout_s=5, sleep=slept.append)
    assert row['outcome'] == 'timeout' and row['rate_limit_waits'] == 0 and len(slow.calls) == 1
