"""E1 unit tests with a fake backend: no torch, no download, no audio files (CLAUDE.md rule 6)."""
import pytest

from experiments.voice.end_to_end.e1_core import (E1Core, E1OutputError, PROMPT_SHA256, build_prompt,
                                                  parse_answer)
from experiments.voice.interface import FRAME_BYTES, VoiceSystem, reset_for_trial
from experiments.voice.systems import SystemUnavailable, load_system

CLOCK = '2026-12-01T10:00:00-08:00'  # a Tuesday


class FakeBackend:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, pcm, prompt):
        self.calls.append((pcm, prompt))
        return self.answer


def run(system, frames=3, **reset):
    reset_for_trial(system, active_task=reset.pop('active_task', True), reference_clock=CLOCK, **reset)
    out = []
    for i in range(frames):
        out += system.feed(b'\x01\x00' * (FRAME_BYTES // 2), 20.0 * (i + 1))
    return out, system.finish()


def test_implements_shared_interface():
    system = E1Core(FakeBackend('{"intent":"STOP"}'))
    assert isinstance(system, VoiceSystem) and system.name == 'E1'


def test_registry_reports_missing_model_libraries_as_unavailable():
    try:
        import torch  # noqa: F401
    except ModuleNotFoundError:
        with pytest.raises(SystemUnavailable, match='E1: (module not found|import failed)'):
            load_system('E1')
    else:
        pytest.skip('torch is installed here; loading E1 would load the real model')


def test_buffers_whole_utterance_then_answers_once():
    backend = FakeBackend('{"intent":"STOP","slots":{},"heard":"stop"}')
    partial, final = run(E1Core(backend), frames=3)
    assert partial == []
    assert len(backend.calls) == 1 and len(backend.calls[0][0]) == 3 * FRAME_BYTES
    (d,) = final
    assert (d.intent, d.audio_end_ms, d.is_final, d.transcript) == ('STOP', 60.0, True, 'stop')
    assert d.emitted_wall_ms is None  # the runner stamps it


def test_correction_slots_are_kept_when_normalized():
    raw = '```json\n{"intent":"correct","slots":{"date":"2026-12-03","time":"16:30"},"heard":"no Thursday"}\n```'
    (d,) = run(E1Core(FakeBackend(raw)))[1]
    assert d.intent == 'CORRECT' and dict(d.slots) == {'date': '2026-12-03', 'time': '16:30'}


def test_unnormalized_slots_are_dropped_and_logged_not_guessed():
    raw = '{"intent":"CREATE_TASK","slots":{"date":"Thursday","time":"4:30 pm","person":"Lee","colour":"red"}}'
    (d,) = run(E1Core(FakeBackend(raw)))[1]
    assert dict(d.slots) == {'person': 'Lee'}
    assert 'dropped slot date' in d.raw and 'dropped slot time' in d.raw and 'dropped slot colour' in d.raw


def test_offset_digit_string_is_the_same_number():
    assert parse_answer('{"intent":"CREATE_TASK","slots":{"remind_offset_minutes":"15"}}')[1] == {
        'remind_offset_minutes': 15}


@pytest.mark.parametrize('raw', ['I think you want to stop.', '{"intent":"HALT"}', '[1,2]', '{"intent": 3}'])
def test_unusable_output_is_an_error_not_a_guess(raw):
    with pytest.raises(E1OutputError) as exc:
        run(E1Core(FakeBackend(raw)))
    assert 'model output' in str(exc.value)


def test_json_inside_extra_text_is_accepted():
    assert parse_answer('Sure! {"intent":"PAUSE","slots":{}} done')[0] == 'PAUSE'


def test_prompt_has_context_but_never_gold_labels():
    backend = FakeBackend('{"intent":"STOP"}')
    run(E1Core(backend), active_task=False, timezone='America/Los_Angeles', execution_phase='speaking')
    prompt = backend.calls[0][1]
    assert 'running: no' in prompt and CLOCK in prompt and 'Tuesday' in prompt
    assert 'America/Los_Angeles' in prompt
    assert 'phase' not in prompt.split('Context:')[1].split('\n')[1]  # phase only shown when a task runs
    assert 'gold' not in prompt.lower()


def test_reset_clears_previous_audio():
    backend = FakeBackend('{"intent":"STOP"}')
    system = E1Core(backend)
    run(system, frames=5)
    run(system, frames=2)
    assert len(backend.calls[1][0]) == 2 * FRAME_BYTES


def test_finish_without_reset_fails_loudly():
    with pytest.raises(RuntimeError):
        E1Core(FakeBackend('{"intent":"STOP"}')).finish()


def test_describe_records_model_license_and_prompt_hash():
    info = E1Core(FakeBackend('{}')).describe()
    assert info['model_id'] == 'Qwen/Qwen2.5-Omni-3B' and 'qwen-research' in info['license']
    assert info['location'] == 'local' and info['prompt_sha256'] == PROMPT_SHA256
    from experiments.voice.eval.check_system import RECOMMENDED_INFO
    assert all(k in info for k in RECOMMENDED_INFO) and info['inference'] == 'local'


def test_prompt_lists_the_coming_week_from_the_reference_clock():
    prompt = build_prompt(active_task=False, reference_clock=CLOCK)
    assert 'Tuesday = 2026-12-01' in prompt and 'Friday = 2026-12-04' in prompt and 'Monday = 2026-12-07' in prompt
    assert 'Never invent' in prompt


def test_build_prompt_mentions_active_phase():
    assert 'phase: waiting_on_tool' in build_prompt(active_task=True, reference_clock=CLOCK,
                                                    execution_phase='waiting_on_tool')
