"""M1 and M1-F with a fake recognizer. No model download."""
from experiments.voice.interface import FRAME_BYTES, VoiceSystem, system_info
from experiments.voice.modular.m1_core import M1FullUtterance, M1System
from experiments.voice.systems import REGISTRY

FRAME = b'\x00' * FRAME_BYTES
CLOCK = '2026-12-01T10:00:00-08:00'
ZONE = 'America/Los_Angeles'


class Script:
    def __init__(self, text: str):
        self.text = text
        self.calls: list[bytes] = []

    def transcribe(self, pcm: bytes) -> str:
        self.calls.append(pcm)
        return self.text


def _flags(*values: bool):
    pending = iter(values)

    def is_speech(_frame: bytes) -> bool:
        return next(pending)

    return is_speech


def _m1(text: str, *flags: bool, hangover_frames: int = 2, start_frames: int = 1) -> tuple[M1System, Script]:
    script = Script(text)
    system = M1System(
        script,
        _flags(*flags) if flags else _flags(True),
        hangover_frames=hangover_frames,
        start_frames=start_frames,
        version='fake',
    )
    return system, script


def test_registry_points_at_these_classes():
    assert REGISTRY['M1'] == 'experiments.voice.modular.m1:M1System'
    assert REGISTRY['M1-F'] == 'experiments.voice.modular.m1:M1FullUtterance'


def test_interface_and_describe():
    system, _script = _m1('stop', True, False, False)
    assert isinstance(system, VoiceSystem)
    assert system.name == 'M1'
    assert not getattr(system, 'is_test_double', False)
    info = system_info(system)
    for key in ('version', 'model', 'weights', 'license', 'inference', 'device'):
        assert key in info
    assert info['inference'] == 'local'
    assert info['model'] == 'small'
    assert info['vad']['hangover_frames'] == 2
    full = M1FullUtterance(Script('stop'), version='fake')
    assert full.name == 'M1-F'
    assert 'hangover_frames' not in full.describe()['vad']


def test_segment_end_emits_during_feed_at_that_frame():
    # silence, speech, two non-speech frames. Hangover is 2, so the detection is on frame 4 (80 ms).
    system, script = _m1('stop', False, True, False, False, hangover_frames=2, start_frames=1)
    system.reset(True, CLOCK, timezone=ZONE, execution_phase='executing')
    assert system.feed(FRAME, 20) == []
    assert system.feed(FRAME, 40) == []
    assert system.feed(FRAME, 60) == []
    found = system.feed(FRAME, 80)
    assert len(found) == 1
    assert found[0].intent == 'STOP'
    assert found[0].audio_end_ms == 80
    assert found[0].is_final is True
    assert found[0].transcript == 'stop'
    assert 'rule=STOP' in found[0].raw
    assert 'execution_phase=executing' in found[0].raw
    assert system.finish() == []
    assert script.calls and script.calls[0]  # the closed segment, not the leading silence


def test_open_segment_is_flushed_when_the_clip_ends():
    system, _script = _m1('pause', True, True, hangover_frames=5, start_frames=1)
    system.reset(True, CLOCK, timezone=ZONE)
    assert system.feed(FRAME, 20) == []
    assert system.feed(FRAME, 40) == []
    found = system.finish()
    assert len(found) == 1 and found[0].intent == 'PAUSE' and found[0].audio_end_ms == 40


def test_full_utterance_answers_only_in_finish():
    script = Script('stop')
    system = M1FullUtterance(script, version='fake')
    system.reset(True, CLOCK, timezone=ZONE)
    assert system.feed(FRAME, 20) == []
    assert system.feed(FRAME, 40) == []
    assert script.calls == []
    found = system.finish()
    assert len(found) == 1
    assert found[0].intent == 'STOP'
    assert found[0].audio_end_ms == 40
    assert script.calls == [FRAME + FRAME]
    assert system.finish() == []


def test_slots_use_the_reference_clock():
    system = M1FullUtterance(Script('remind me 30 minutes before Friday at 5 pm'), version='fake')
    system.reset(False, CLOCK, timezone=ZONE)
    system.feed(FRAME, 20)
    found = system.finish()
    assert found[0].intent == 'CREATE_TASK'
    assert dict(found[0].slots) == {
        'date': '2026-12-04',
        'time': '17:00',
        'remind_offset_minutes': 30,
    }


def test_missing_timezone_defaults_and_is_recorded():
    system = M1FullUtterance(Script('Friday at 5 pm'), version='fake')
    system.reset(False, CLOCK)
    system.feed(FRAME, 20)
    found = system.finish()
    assert found[0].slots['date'] == '2026-12-04'
    assert 'defaulted=true' in found[0].raw
    assert 'America/Los_Angeles' in found[0].raw


def test_empty_transcript_emits_nothing():
    system = M1FullUtterance(Script('   '), version='fake')
    system.reset(False, CLOCK, timezone=ZONE)
    system.feed(FRAME, 20)
    assert system.finish() == []


def test_ambiguous_person_is_not_guessed():
    system = M1FullUtterance(Script('remind Alex or Jordan Friday at 5 pm'), version='fake')
    system.reset(False, CLOCK, timezone=ZONE)
    system.feed(FRAME, 20)
    found = system.finish()
    assert found[0].intent == 'CREATE_TASK'
    assert dict(found[0].slots) == {}
    assert 'slots=omitted' in found[0].raw
    assert 'person' not in found[0].slots


def test_active_task_keeps_chatter_off_create():
    chat = M1FullUtterance(Script('mm-hmm'), version='fake')
    chat.reset(True, CLOCK, timezone=ZONE)
    chat.feed(FRAME, 20)
    assert chat.finish()[0].intent == 'CONVERSATION'
    fresh = M1FullUtterance(Script('mm-hmm'), version='fake')
    fresh.reset(False, CLOCK, timezone=ZONE)
    fresh.feed(FRAME, 20)
    assert fresh.finish()[0].intent == 'CREATE_TASK'


def test_reset_drops_an_open_segment():
    system, script = _m1('stop', True, hangover_frames=5, start_frames=1)
    system.reset(True, CLOCK, timezone=ZONE)
    system.feed(FRAME, 20)
    system.reset(True, CLOCK, timezone=ZONE)
    assert system.finish() == []
    assert script.calls == []
