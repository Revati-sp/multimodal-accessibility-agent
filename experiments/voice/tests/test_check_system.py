import sys
import types

import pytest

from experiments.voice import systems
from experiments.voice.eval.check_system import check
from experiments.voice.interface import Detection
from experiments.voice.tests.conftest import clip_line


@pytest.fixture
def manifest_path(make_manifest):
    return make_manifest([
        clip_line(clip_id='stop', file='c/stop.wav', command_onset_ms=300, command_offset_ms=600),
        clip_line(clip_id='uh', file='c/uh.wav', category='backchannel', gold_intent='CONVERSATION',
                  transcript='uh-huh', command_onset_ms=None, command_offset_ms=None),
    ], wav_ms=1000)


def collect():
    lines = []
    return lines, lines.append


def test_oracle_is_ready_but_flagged_as_test_double(manifest_path):
    lines, out = collect()
    assert check('ORACLE', manifest_path, out=out) == 0
    text = '\n'.join(lines)
    assert 'READY' in text and 'test double' in text and 'describe() should also report' in text


def test_missing_system_is_not_ready(manifest_path, ghost_system):
    lines, out = collect()
    assert check(ghost_system, manifest_path, out=out) == 2
    assert 'module not found' in lines[0]


def _register(monkeypatch, name, cls):
    module = types.ModuleType(f'mod_{name}')
    setattr(module, name, cls)
    monkeypatch.setitem(sys.modules, f'mod_{name}', module)
    monkeypatch.setitem(systems.REGISTRY, name, f'mod_{name}:{name}')


def test_system_with_problems(monkeypatch, manifest_path):
    class Mute:
        name = 'MUTE'

        def describe(self):
            return {'inference': 'cloud'}

        def reset(self, active_task, reference_clock):
            pass

        def feed(self, pcm_frame, audio_end_ms):
            return []

        def finish(self):
            return []
    _register(monkeypatch, 'Mute', Mute)
    lines, out = collect()
    assert check('Mute', manifest_path, out=out) == 1
    text = '\n'.join(lines)
    assert "must be 'local' or 'hosted'" in text and 'no final detection on any clip' in text


def test_complete_real_system_is_ready(monkeypatch, manifest_path):
    class Good:
        name = 'GOOD'

        def describe(self):
            return {'version': '1', 'model': 'm', 'weights': 'abc', 'license': 'MIT', 'inference': 'local', 'device': 'cpu'}

        def reset(self, active_task, reference_clock):
            pass

        def feed(self, pcm_frame, audio_end_ms):
            return []

        def finish(self):
            return [Detection(audio_end_ms=1000, intent='CONVERSATION', transcript='uh huh')]
    _register(monkeypatch, 'Good', Good)
    lines, out = collect()
    assert check('Good', manifest_path, out=out) == 0
    assert not any(line.startswith(('WARNING', 'PROBLEM')) for line in lines)
