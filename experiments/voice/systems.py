"""Name -> system class, so the runner can be told ``--systems ORACLE,M1,E1``.

Each system adds one line here and keeps its code in its own folder
(``modular/``, ``end_to_end/``, ``tts/``). Imports happen only when a system is
asked for, so a missing model library makes that one system unavailable (with the reason
recorded), never the whole run.
"""
from __future__ import annotations

import importlib
from typing import Any

from experiments.voice.interface import VoiceSystem

REGISTRY: dict[str, str] = {
    # Test doubles (evaluation harness). Not results.
    'ORACLE': 'experiments.voice.eval.fake_systems:OracleSystem',
    'ALWAYS_STOP': 'experiments.voice.eval.fake_systems:AlwaysStopSystem',
    'SILENT': 'experiments.voice.eval.fake_systems:SilentSystem',
    # Real systems: filled in as each system is built.
    'M1': 'experiments.voice.modular.m1:M1System',              # modular: VAD-split + faster-whisper small + rules
    'M1-F': 'experiments.voice.modular.m1:M1FullUtterance',     # modular: same weights/rules, full utterance
    'E1': 'experiments.voice.end_to_end.e1:E1System',           # end-to-end: Qwen2.5-Omni-3B (audio-native)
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
