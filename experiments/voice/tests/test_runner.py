import sys
import types

import pytest

from experiments.voice import systems
from experiments.voice.eval.fake_systems import OracleSystem, RaisingSystem, SlowSystem
from experiments.voice.eval.runner import RunRefused, _parse_system_args, run, run_trial
from experiments.voice.eval.scorer import score_trial
from experiments.voice.eval.trial import ERROR, NOT_RUN, OK
from experiments.voice.interface import Detection
from experiments.voice.manifest import load_manifest
from experiments.voice.tests.conftest import clip_line, write_wav


@pytest.fixture
def manifest(make_manifest):
    return load_manifest(make_manifest([
        clip_line(clip_id='stop', file='c/stop.wav', command_onset_ms=300, command_offset_ms=600),
        clip_line(clip_id='uh', file='c/uh.wav', category='backchannel', gold_intent='CONVERSATION',
                  transcript='uh-huh', command_onset_ms=None, command_offset_ms=None),
    ], wav_ms=1000))


def test_virtual_oracle_latency_is_its_delay(manifest):
    t = run_trial(OracleSystem(delay_ms=300), manifest, manifest.clips[0], mode='virtual')
    row = score_trial(t)
    assert t.status == OK and t.frames == 50
    assert 300 <= row['latency_first_ms'] < 305 and row['audio_context_ms'] == 300


def test_realtime_oracle_is_paced_by_the_audio(manifest):
    t = run_trial(OracleSystem(delay_ms=200), manifest, manifest.clips[0], mode='realtime')
    row = score_trial(t)
    assert t.status == OK and t.wall_total_ms >= 1000           # cannot finish before the audio ends
    assert 195 <= row['latency_first_ms'] < 320, row            # 200 ms + scheduling jitter
    assert row['audio_context_ms'] == 200


@pytest.mark.parametrize('mode', ['virtual', 'realtime'])
def test_slower_than_real_time_shows_up_as_latency(make_manifest, mode):
    m = load_manifest(make_manifest([clip_line(command_onset_ms=100, command_offset_ms=200)], wav_ms=400))
    t = run_trial(SlowSystem(OracleSystem(delay_ms=0), sleep_ms=40), m, m.clips[0], mode=mode)
    row = score_trial(t)
    # The command ends at 200 ms (a frame end), so the audio context is 0, but 10 frames of 40 ms
    # compute (~400 ms) pass before that frame is processed: ~200 ms of latency from compute alone.
    assert row['audio_context_ms'] == 0 and row['latency_first_ms'] > 150
    assert t.max_queue_lag_ms > 100 and t.processing_ms > 700


def test_runner_stamp_overrides_a_system_supplied_time(manifest):
    class Liar(OracleSystem):
        def feed(self, pcm_frame, audio_end_ms):
            return [Detection(audio_end_ms=d.audio_end_ms, intent=d.intent, emitted_wall_ms=0.0)
                    for d in super().feed(pcm_frame, audio_end_ms)]
    t = run_trial(Liar(delay_ms=100), manifest, manifest.clips[0], mode='virtual')
    assert t.detections[0].emitted_wall_ms >= 700


def test_exceptions_and_bad_output_become_error_trials(manifest):
    t = run_trial(RaisingSystem(fail_on=['stop']), manifest, manifest.clips[0], mode='virtual')
    assert t.status == ERROR and 'RuntimeError: injected failure on stop' in t.error

    class BadOutput(OracleSystem):
        def finish(self):
            return {'intent': 'STOP'}
    t = run_trial(BadOutput(), manifest, manifest.clips[1], mode='realtime')
    assert t.status == ERROR and 'must return list[Detection]' in t.error


def test_changed_audio_file_is_an_error_not_a_crash(manifest):
    write_wav(manifest.audio_path(manifest.clips[0]), 500)
    t = run_trial(OracleSystem(), manifest, manifest.clips[0], mode='virtual')
    assert t.status == ERROR and t.error.startswith('audio:')


class _Spy:
    """A 'real' system (not a test double) that records everything it is given."""
    name = 'SPY'
    calls: list = []

    def reset(self, active_task, reference_clock, **context):
        _Spy.calls.append(('reset', active_task, reference_clock, context))

    def prime(self, clip):  # must never be called for a non-test-double
        _Spy.calls.append(('prime', clip))

    def feed(self, pcm_frame, audio_end_ms):
        return []

    def finish(self):
        return [Detection(audio_end_ms=1000, intent='CONVERSATION')]


def test_real_systems_never_see_gold_labels(manifest):
    _Spy.calls = []
    run_trial(_Spy(), manifest, manifest.clips[0], mode='virtual')
    assert [c[0] for c in _Spy.calls] == ['reset']
    _, active, clock, context = _Spy.calls[0]
    assert set(context) == {'timezone', 'execution_phase'}
    assert 'STOP' not in repr(_Spy.calls) and 'stop' not in repr(context)


def test_run_records_not_run_init_failure_warmup_and_repeats(manifest, monkeypatch, ghost_system):
    module = types.ModuleType('broken_init_mod')

    class Broken:
        name = 'BROKEN'

        def __init__(self):
            raise RuntimeError('CUDA out of memory')
    module.Broken = Broken
    monkeypatch.setitem(sys.modules, 'broken_init_mod', module)
    monkeypatch.setitem(systems.REGISTRY, 'BROKEN', 'broken_init_mod:Broken')
    out = run(manifest, ['ORACLE', 'GHOST', 'BROKEN'], mode='virtual', repeats=2, warmup=1, log=lambda *_: None)
    by_system = {}
    for t in out['trials']:
        by_system.setdefault(t.system, []).append(t)
    assert len(by_system['ORACLE']) == 4 and all(t.repeat in (0, 1) for t in by_system['ORACLE'])  # warm-up excluded
    assert out['systems']['ORACLE']['warmup_trials'] == 1
    assert [t.status for t in by_system['GHOST']] == [NOT_RUN, NOT_RUN]
    assert 'module not found' in by_system['GHOST'][0].error
    assert out['systems']['BROKEN']['status'] == NOT_RUN and 'CUDA out of memory' in out['systems']['BROKEN']['reason']


def test_run_refuses_unaudited_labels(make_manifest):
    bad = load_manifest(make_manifest([clip_line(
        category='date_time', gold_intent='CREATE_TASK', active_task=False, execution_phase=None,
        command_onset_ms=None, command_offset_ms=None, transcript='add it on friday', gold_slots={'date': '2026-12-03'})]))
    with pytest.raises(RunRefused, match='is a Thursday'):
        run(bad, ['ORACLE'], mode='virtual', log=lambda *_: None)
    out = run(bad, ['ORACLE'], mode='virtual', allow_label_issues=True, log=lambda *_: None)
    assert len(out['issues']) == 1 and len(out['trials']) == 1


def test_limit_and_validation(manifest):
    out = run(manifest, ['ORACLE'], mode='virtual', limit=1, warmup=0, log=lambda *_: None)
    assert [t.clip.clip_id for t in out['trials']] == ['stop']
    with pytest.raises(ValueError):
        run(manifest, ['ORACLE'], repeats=0)
    with pytest.raises(ValueError):
        run_trial(OracleSystem(), manifest, manifest.clips[0], mode='fast')


def test_system_args():
    assert _parse_system_args(['ORACLE.delay_ms=300', 'E1.model=qwen', 'E1.temp=0.5']) == {
        'ORACLE': {'delay_ms': 300}, 'E1': {'model': 'qwen', 'temp': 0.5}}
    for bad in ('ORACLE=3', 'ORACLE.delay_ms', '.x=1'):
        with pytest.raises(ValueError):
            _parse_system_args([bad])
