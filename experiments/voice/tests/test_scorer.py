"""Scorer rules on hand-built trials with known detections and wall stamps."""
import pytest

from experiments.voice.eval.scorer import score_trial, summarize
from experiments.voice.eval.trial import ERROR, NOT_RUN, OK, TrialResult
from experiments.voice.interface import Detection
from experiments.voice.manifest import load_manifest
from experiments.voice.tests.conftest import clip_line


@pytest.fixture
def clips(make_manifest):
    manifest = load_manifest(make_manifest([
        clip_line(clip_id='stop', file='c/stop.wav', command_onset_ms=400, command_offset_ms=800),
        clip_line(clip_id='corr', file='c/corr.wav', category='mid_sentence_correction', gold_intent='CORRECT',
                  transcript='add it on friday no actually thursday at 4:30 pm',
                  gold_slots={'date': '2026-12-03', 'time': '16:30'}, command_onset_ms=None, command_offset_ms=None),
        clip_line(clip_id='uh', file='c/uh.wav', category='backchannel', gold_intent='CONVERSATION',
                  transcript='uh-huh', command_onset_ms=None, command_offset_ms=None),
    ], wav_ms=3000))
    return {c.clip_id: c for c in manifest.clips}


def det(audio, wall, intent, final=True, **kw):
    return Detection(audio_end_ms=audio, intent=intent, is_final=final, emitted_wall_ms=wall, **kw)


def trial(clip, dets, status=OK, system='S', error=None):
    return TrialResult(clip=clip, system=system, repeat=0, status=status, mode='virtual', detections=dets,
                       processing_ms=600.0, wall_total_ms=3100.0, error=error)


def test_latency_first_partial_vs_final_and_audio_context(clips):
    row = score_trial(trial(clips['stop'], [
        det(780, 850, 'STOP', final=False),   # partial before the word ends: audio context -20
        det(1000, 1250, 'STOP'),
    ]))
    assert row['intent_correct'] and not row['missed_command']
    assert (row['latency_first_ms'], row['latency_final_ms'], row['audio_context_ms']) == (50, 450, -20)
    assert row['within_target'] and row['premature_stops'] == 0 and row['retracted_stops'] == 0
    assert row['rtf'] == pytest.approx(0.2)


def test_premature_detection_is_not_latency(clips):
    row = score_trial(trial(clips['stop'], [det(200, 210, 'STOP'), det(900, 1300, 'PAUSE')]))
    assert row['premature_stops'] == 1 and row['latency_first_ms'] == 500
    assert not row['intent_correct']  # last final is PAUSE, gold STOP: misclassified but not missed
    assert not row['missed_command']


def test_missed_when_only_after_window_or_never(clips):
    late = score_trial(trial(clips['stop'], [det(3000, 3900, 'STOP')]), window_ms=3000)
    assert late['missed_command'] and late['latency_first_ms'] is None and not late['within_target']
    assert late['intent_correct']  # still correct intent: missed is reported separately
    none = score_trial(trial(clips['stop'], [det(3000, 3100, 'CONVERSATION')]))
    assert none['missed_command'] and not none['intent_correct']


def test_slow_detection_is_not_within_target(clips):
    row = score_trial(trial(clips['stop'], [det(820, 1900, 'STOP')]))
    assert row['latency_first_ms'] == 1100 and not row['within_target'] and not row['missed_command']


def test_slots_field_level_and_correction_success(clips):
    good = score_trial(trial(clips['corr'], [det(3000, 3050, 'CORRECT', slots={
        'date': '2026-12-03', 'time': '16:30', 'person': 'extra is ignored'})]))
    assert good['slots_exact'] and good['date_correct'] and good['time_correct'] and good['person_correct'] is None
    assert good['correction_success']
    wrong = score_trial(trial(clips['corr'], [det(3000, 3050, 'CORRECT', slots={'date': '2026-12-04', 'time': '16:30'})]))
    assert not wrong['slots_exact'] and not wrong['date_correct'] and wrong['time_correct']
    assert not wrong['correction_success']


def test_accuracy_uses_last_final_not_partials(clips):
    row = score_trial(trial(clips['corr'], [
        det(1000, 1010, 'CORRECT', slots={'date': '2026-12-04'}),
        det(2000, 2010, 'CREATE_TASK', final=False),
        det(3000, 3010, 'CORRECT', slots={'date': '2026-12-03', 'time': '16:30'}),
    ]))
    assert row['pred_intent'] == 'CORRECT' and row['slots_exact']


def test_false_stops_collapse_partial_plus_final_and_count_retractions(clips):
    row = score_trial(trial(clips['uh'], [
        det(500, 510, 'STOP', final=False), det(600, 620, 'STOP'),       # one event
        det(1500, 1510, 'PAUSE', final=False),                          # second event, retracted
        det(2900, 2910, 'CONVERSATION'),
    ]))
    assert row['false_stops'] == 2 and row['retracted_stops'] == 1 and row['intent_correct']


def test_error_and_not_run_rows(clips):
    err = score_trial(trial(clips['stop'], [det(900, 950, 'STOP')], status=ERROR, error='run: RuntimeError: x'))
    assert err['pred_intent'] == 'NONE' and not err['intent_correct']
    assert err['latency_first_ms'] == 150  # the stop before the crash still happened
    nr = score_trial(trial(clips['stop'], [], status=NOT_RUN, error='E1: no GPU'))
    assert nr['status'] == NOT_RUN and 'intent_correct' not in nr


def test_wer_uses_last_transcript(clips):
    row = score_trial(trial(clips['corr'], [det(3000, 3010, 'CORRECT', transcript='add it on friday no actually thursday at 4:30 p m')]))
    assert (row['wer_errors'], row['wer_ref_words']) == (2, 10)


def test_summary_counts_denominators_and_intervals(clips):
    rows = [
        score_trial(trial(clips['stop'], [det(820, 900, 'STOP')])),
        score_trial(trial(clips['corr'], [det(3000, 3010, 'CORRECT', slots={'date': '2026-12-03', 'time': '16:30'})])),
        score_trial(trial(clips['uh'], [det(500, 510, 'STOP')])),  # false stop, wrong intent
        score_trial(trial(clips['stop'], [], status=NOT_RUN, system='E1', error='E1: module not found')),
    ]
    summary = {(s['system'], s['group']): s for s in summarize(rows, not_run={'E1': 'E1: module not found'})}
    s = summary[('S', 'ALL')]
    assert (s['intent_k'], s['intent_n']) == (2, 3) and s['intent_lo'] < 0.67 < s['intent_hi']
    assert (s['command_n'], s['missed_k'], s['within_target_k']) == (1, 0, 1)
    assert s['latency_first_p50'] == 100 and s['latency_first_n'] == 1
    assert s['false_stops'] == 1 and s['noncommand_minutes'] == pytest.approx(0.1)  # 2 x 3 s
    assert s['false_stops_per_min'] == pytest.approx(10.0)
    assert (s['correction_k'], s['correction_n']) == (1, 1)
    assert summary[('S', 'category:backchannel')]['intent_k'] == 0
    e1 = summary[('E1', 'ALL')]
    assert e1['status'] == NOT_RUN and e1['not_run_reason'] == 'E1: module not found' and e1['intent_n'] is None
