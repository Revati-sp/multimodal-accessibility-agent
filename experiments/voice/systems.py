"""Name -> system class, so the runner can be told ``--systems ORACLE,M1,E1``.

Each owner adds one line for their own system and keeps the code in their own folder
(``modular/`` Ramya, ``end_to_end/`` Yukta, ``tts/`` Revati). Imports happen only when a system is
asked for, so a missing model library makes that one system unavailable (with the reason
recorded), never the whole run.
"""
from __future__ import annotations

import importlib
from typing import Any

from experiments.voice.interface import VoiceSystem

REGISTRY: dict[str, str] = {
    # Test doubles (Disha). Not results.
    'ORACLE': 'experiments.voice.eval.fake_systems:OracleSystem',
    'ALWAYS_STOP': 'experiments.voice.eval.fake_systems:AlwaysStopSystem',
    'SILENT': 'experiments.voice.eval.fake_systems:SilentSystem',
    # Real systems: the owners fill these in.
    'M1': 'experiments.voice.modular.m1:M1System',              # Ramya: VAD-split + faster-whisper small + rules
    'M1-F': 'experiments.voice.modular.m1:M1FullUtterance',     # Ramya: same weights/rules, full utterance
    'E1': 'experiments.voice.end_to_end.e1:E1System',           # Yukta: Qwen2.5-Omni-3B (audio-native)
}


class SystemUnavailable(RuntimeError):
    """A registered system could not be loaded; the message says why. Reported as NOT_RUN with
    this reason, never as a score."""


def load_system(name: str, **kwargs: Any) -> VoiceSystem:
    if name not in REGISTRY:
        raise KeyError(f'unknown system {name!r}; known: {", ".join(sorted(REGISTRY))}')
    module_name, _, attr = REGISTRY[name].partition(':')
    try:
        cls = getattr(importlib.import_module(module_name), attr)
    except ModuleNotFoundError as exc:
        raise SystemUnavailable(f'{name}: module not found ({exc.name})') from None
    except ImportError as exc:
        raise SystemUnavailable(f'{name}: import failed ({exc})') from None
    except AttributeError:
        raise SystemUnavailable(f'{name}: {module_name} has no {attr}') from None
    system = cls(**kwargs)
    if not isinstance(system, VoiceSystem):
        raise SystemUnavailable(f'{name}: {attr} does not implement VoiceSystem '
                                '(name, reset, feed, finish)')
    return system
