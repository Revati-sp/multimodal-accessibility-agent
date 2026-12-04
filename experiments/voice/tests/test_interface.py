import pytest

from experiments.voice import interface
from experiments.voice.eval import fake_systems
from experiments.voice.interface import (
    FRAME_BYTES, INTENTS, Detection, VoiceSystem, reset_for_trial, system_info,
)


def test_frame_constants():
    assert (interface.FRAME_SAMPLES, FRAME_BYTES) == (320, 640)


def test_intents_cover_every_kind_ramyas_classifier_returns():
    from services.speech_intent import intent as ramya
    returned = set(ramya._EXACT.values()) | {kind for _, kind in ramya._PREFIXES} | {'CREATE_TASK', 'CONVERSATION'}
    assert returned <= set(INTENTS)


def test_valid_detection_with_plan_field_names():
    d = Detection(audio_end_ms=820.0, intent='CORRECT', transcript='actually thursday', is_final=False,
                  slots={'date': '2026-12-03', 'time': '16:30', 'person': 'Professor Lee',
                         'remind_offset_minutes': 2880}, raw='{"intent": "CORRECT"}')
    assert d.emitted_wall_ms is None  # the runner stamps it, not the system
    assert Detection(audio_end_ms=0, intent='STOP', emitted_wall_ms=12.5).emitted_wall_ms == 12.5


@pytest.mark.parametrize('kwargs, message', [
    ({'audio_end_ms': -20, 'intent': 'STOP'}, 'audio_end_ms'),
    ({'audio_end_ms': float('nan'), 'intent': 'STOP'}, 'audio_end_ms'),
    ({'audio_end_ms': True, 'intent': 'STOP'}, 'audio_end_ms'),
    ({'audio_end_ms': '20', 'intent': 'STOP'}, 'audio_end_ms'),
    ({'audio_end_ms': 0, 'intent': 'stop'}, 'unknown intent'),
    ({'audio_end_ms': 0, 'intent': 'CORRECT', 'slots': {'date': 'Thursday'}}, 'not normalized'),
    ({'audio_end_ms': 0, 'intent': 'CORRECT', 'slots': {'time': '24:00'}}, 'not normalized'),
    ({'audio_end_ms': 0, 'intent': 'CREATE_TASK', 'slots': {'person': ' '}}, 'not normalized'),
    ({'audio_end_ms': 0, 'intent': 'CREATE_TASK', 'slots': {'remind_offset_minutes': -5}}, 'non-negative'),
    ({'audio_end_ms': 0, 'intent': 'CREATE_TASK', 'slots': {'title': 'x'}}, 'unknown slot'),
    ({'audio_end_ms': 0, 'intent': 'STOP', 'slots': None}, 'mapping'),
    ({'audio_end_ms': 0, 'intent': 'STOP', 'is_final': 1}, 'is_final'),
    ({'audio_end_ms': 0, 'intent': 'STOP', 'transcript': 5}, 'transcript'),
    ({'audio_end_ms': 0, 'intent': 'STOP', 'raw': {'a': 1}}, 'raw'),
    ({'audio_end_ms': 0, 'intent': 'STOP', 'emitted_wall_ms': -1}, 'emitted_wall_ms'),
])
def test_invalid_detection_rejected(kwargs, message):
    with pytest.raises(ValueError, match=message):
        Detection(**kwargs)


@pytest.mark.parametrize('system', [
    fake_systems.OracleSystem(), fake_systems.AlwaysStopSystem(), fake_systems.SilentSystem(),
    fake_systems.SlowSystem(sleep_ms=0), fake_systems.RaisingSystem(fail_on=[]),
])
def test_fakes_implement_the_plan_interface(system):
    assert isinstance(system, VoiceSystem)
    assert system.is_test_double is True
    assert 'test double' in system_info(system)['kind']


class _PlanShaped:
    """Exactly the plan's two-argument reset, no describe()."""
    name = 'PLAN'

    def reset(self, active_task, reference_clock):
        self.got = (active_task, reference_clock)

    def feed(self, pcm_frame, audio_end_ms):
        return []

    def finish(self):
        return []


class _WantsContext(_PlanShaped):
    def reset(self, active_task, reference_clock, *, execution_phase=None):
        self.got = (active_task, reference_clock, execution_phase)


class _TakesAnything(_PlanShaped):
    def reset(self, active_task, reference_clock, **context):
        self.got = (active_task, reference_clock, context)


def test_reset_passes_optional_context_only_to_systems_that_accept_it():
    ctx = dict(timezone='America/Los_Angeles', execution_phase='waiting_on_tool')
    plan, wants, anything = _PlanShaped(), _WantsContext(), _TakesAnything()
    for system in (plan, wants, anything):
        reset_for_trial(system, active_task=True, reference_clock='2026-12-01T10:00:00-08:00', **ctx)
    assert plan.got == (True, '2026-12-01T10:00:00-08:00')
    assert wants.got[2] == 'waiting_on_tool'
    assert anything.got[2] == ctx
    with pytest.raises(TypeError, match='unknown reset context'):
        reset_for_trial(plan, active_task=True, reference_clock='x', gold_intent='STOP')  # no label leaks


def test_system_info_without_describe():
    assert system_info(_PlanShaped()) == {'system': 'PLAN'}
