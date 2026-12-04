"""The fakes behave exactly as documented, driven by a minimal loop (the real runner comes next)."""
import time

import pytest

from experiments.voice.eval.fake_systems import (
    AlwaysStopSystem, OracleSystem, RaisingSystem, SilentSystem, SlowSystem,
)
from experiments.voice.interface import FRAME_BYTES, FRAME_MS, reset_for_trial
from experiments.voice.manifest import load_manifest
from experiments.voice.tests.conftest import clip_line


def drive(system, clip):
    """Feed silence frames for the clip's duration; return (detections, frames fed)."""
    if getattr(system, 'is_test_double', False):
        system.prime(clip)
    reset_for_trial(system, active_task=clip.active_task, reference_clock=clip.reference_clock,
                    timezone=clip.timezone, execution_phase=clip.execution_phase)
    out, frames = [], 0
    for end_ms in range(FRAME_MS, clip.duration_ms + FRAME_MS, FRAME_MS):
        out += system.feed(bytes(FRAME_BYTES), end_ms)
        frames += 1
    return out + system.finish(), frames


@pytest.fixture
def clips(make_manifest):
    return load_manifest(make_manifest([
        clip_line(clip_id='stop-1', file='c/stop-1.wav', command_onset_ms=400, command_offset_ms=810),
        clip_line(clip_id='corr-1', file='c/corr-1.wav', category='mid_sentence_correction',
                  gold_intent='CORRECT', transcript='friday no actually thursday',
                  gold_slots={'date': '2026-12-03'}, command_onset_ms=None, command_offset_ms=None),
        clip_line(clip_id='uh-1', file='c/uh-1.wav', category='backchannel', gold_intent='CONVERSATION',
                  transcript='uh-huh', command_onset_ms=None, command_offset_ms=None),
    ], wav_ms=2000)).clips


def test_oracle_reports_command_at_first_frame_after_offset_plus_delay(clips):
    stop, _, _ = clips
    (d,), frames = drive(OracleSystem(delay_ms=300), stop)
    assert frames == 100
    # 810 + 300 = 1110 ms -> the first frame END at or after it is 1120 ms
    assert d.intent == 'STOP' and d.is_final and d.audio_end_ms == 1120


def test_oracle_zero_delay_and_exact_boundary(clips):
    stop = clips[0]
    (d,), _ = drive(OracleSystem(delay_ms=0), stop)
    assert d.audio_end_ms == 820
    (d,), _ = drive(OracleSystem(delay_ms=190), stop)  # 1000 is a frame end
    assert d.audio_end_ms == 1000


def test_oracle_answers_non_commands_at_the_end_with_gold_slots(clips):
    _, corr, uh = clips
    (d,), _ = drive(OracleSystem(), corr)
    assert (d.intent, dict(d.slots), d.audio_end_ms) == ('CORRECT', {'date': '2026-12-03'}, 2000)
    (d,), _ = drive(OracleSystem(), uh)
    assert d.intent == 'CONVERSATION'


def test_oracle_is_reset_between_clips(clips):
    oracle = OracleSystem(delay_ms=0)
    first, _ = drive(oracle, clips[0])
    second, _ = drive(oracle, clips[0])
    assert len(first) == len(second) == 1


def test_oracle_rejects_negative_delay():
    with pytest.raises(ValueError):
        OracleSystem(delay_ms=-1)


def test_always_stop_says_stop_once_per_clip(clips):
    system = AlwaysStopSystem()
    for clip in clips:
        out, _ = drive(system, clip)
        assert [(d.intent, d.audio_end_ms) for d in out] == [('STOP', FRAME_MS)]


def test_silent_says_nothing(clips):
    for clip in clips:
        assert drive(SilentSystem(), clip)[0] == []


def test_slow_system_takes_longer_than_the_audio(make_manifest):
    clip = load_manifest(make_manifest([clip_line(command_onset_ms=100, command_offset_ms=200)],
                                       wav_ms=200)).clips[0]
    start = time.perf_counter()
    out, frames = drive(SlowSystem(sleep_ms=30), clip)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert frames == 10 and elapsed_ms >= 10 * 30 > clip.duration_ms
    assert [d.intent for d in out] == ['STOP']  # still the inner oracle's answer


def test_raising_system_fails_only_on_listed_clips(clips):
    system = RaisingSystem(fail_on=['stop-1'])
    with pytest.raises(RuntimeError, match='injected failure on stop-1'):
        drive(system, clips[0])
    out, _ = drive(system, clips[1])
    assert [d.intent for d in out] == ['CORRECT']
