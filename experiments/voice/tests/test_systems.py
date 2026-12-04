import sys
import types

import pytest

from experiments.voice import systems
from experiments.voice.eval.fake_systems import OracleSystem
from experiments.voice.systems import SystemUnavailable, load_system


def test_loads_fake_with_kwargs():
    oracle = load_system('ORACLE', delay_ms=120)
    assert isinstance(oracle, OracleSystem) and oracle.delay_ms == 120


def test_unknown_name():
    with pytest.raises(KeyError, match='unknown system'):
        load_system('M9')


def test_missing_module_is_unavailable_with_reason(ghost_system):
    with pytest.raises(SystemUnavailable, match='GHOST: module not found'):
        load_system(ghost_system)


def test_real_systems_are_registered():
    assert {'M1', 'M1-F', 'E1'} <= set(systems.REGISTRY)


def test_missing_class_and_wrong_shape(monkeypatch):
    module = types.ModuleType('fake_voice_mod')

    class NotASystem:
        name = 'X'

    module.NotASystem = NotASystem
    monkeypatch.setitem(sys.modules, 'fake_voice_mod', module)
    monkeypatch.setitem(systems.REGISTRY, 'NOCLASS', 'fake_voice_mod:Missing')
    monkeypatch.setitem(systems.REGISTRY, 'WRONG', 'fake_voice_mod:NotASystem')
    with pytest.raises(SystemUnavailable, match='has no Missing'):
        load_system('NOCLASS')
    with pytest.raises(SystemUnavailable, match='does not implement VoiceSystem'):
        load_system('WRONG')


def test_failing_import_inside_a_system_is_reported(monkeypatch):
    monkeypatch.setitem(systems.REGISTRY, 'BROKEN', 'experiments.voice.tests._broken_system:S')
    with pytest.raises(SystemUnavailable, match='BROKEN: module not found \\(some_missing_model_lib\\)'):
        load_system('BROKEN')
