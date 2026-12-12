"""The one interface every voice system in the experiment implements (team plan, section 5.2).

Every system (modular, audio-native, fake) is driven the same way by the evaluation runner:
``reset`` once per trial, then ``feed`` with consecutive 20 ms frames of 16 kHz mono 16-bit PCM at
a controlled real-time cadence, then ``finish``. A system that needs the whole clip buffers inside
``feed`` and answers in ``finish``; it is still scored on real wall time.

Component: Evaluation and Research Layer. Changing this file changes every system: agree it with every layer first.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

SAMPLE_RATE = 16_000
SAMPLE_WIDTH = 2  # bytes, signed 16-bit little-endian
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH  # 640

# Frozen intent enum: the intent kinds of services/speech_intent/intent.py. tests/test_interface.py
# checks that every kind her classifier can return is listed here.
INTENTS = (
    'CREATE_TASK', 'PAUSE', 'RESUME', 'STOP', 'STATUS', 'CORRECT', 'APPROVE', 'REJECT', 'CONVERSATION',
)
# Critical control commands: their latency, misses and false stops are measured.
CONTROL_INTENTS = ('PAUSE', 'STOP')

# Frozen slot schema. Slots are returned normalized, so the scorer never parses free text.
SLOT_FORMATS = {
    'date': re.compile(r'^\d{4}-\d{2}-\d{2}$'),          # ISO date, resolved with the reference clock
    'time': re.compile(r'^([01]\d|2[0-3]):[0-5]\d$'),     # 24-hour HH:MM
    'person': re.compile(r'^\S.*$'),                     # a name as spoken, e.g. "Professor Lee"
    'remind_offset_minutes': None,                       # non-negative int
}


def check_slots(slots: Mapping[str, Any]) -> None:
    """Raise ValueError unless every slot is a known key in its normalized form."""
    if not isinstance(slots, Mapping):
        raise ValueError('slots must be a mapping')
    for key, value in slots.items():
        if key not in SLOT_FORMATS:
            raise ValueError(f'unknown slot {key!r} (allowed: {", ".join(SLOT_FORMATS)})')
        pattern = SLOT_FORMATS[key]
        if pattern is None:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f'slot {key!r} must be a non-negative int')
        elif not isinstance(value, str) or not pattern.match(value):
            raise ValueError(f'slot {key!r}={value!r} is not normalized')


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value  # not NaN


@dataclass(frozen=True)
class Detection:
    """One decision by a system.

    Field names follow the team plan. ``emitted_wall_ms`` comes last and defaults to None because
    the **runner** stamps it (monotonic wall time since playback start, taken when it receives the
    detection), so a slow system cannot under-report its own lag. A system leaves it None.

    ``audio_end_ms`` is the last audio timestamp consumed for this decision. ``is_final=False``
    marks a provisional decision (first partial detection); it is reported separately from the
    final confirmation. ``raw`` holds the model's raw response (or parse failure text) for the log.
    """
    audio_end_ms: float
    intent: str
    slots: Mapping[str, Any] = field(default_factory=dict)
    transcript: str | None = None
    is_final: bool = True
    raw: str | None = None
    emitted_wall_ms: float | None = None

    def __post_init__(self) -> None:
        if not _number(self.audio_end_ms) or self.audio_end_ms < 0:
            raise ValueError('audio_end_ms must be a non-negative number')
        if self.intent not in INTENTS:
            raise ValueError(f'unknown intent {self.intent!r}')
        check_slots(self.slots)
        for name in ('transcript', 'raw'):
            if getattr(self, name) is not None and not isinstance(getattr(self, name), str):
                raise ValueError(f'{name} must be a string or None')
        if not isinstance(self.is_final, bool):
            raise ValueError('is_final must be a bool')
        if self.emitted_wall_ms is not None and (not _number(self.emitted_wall_ms) or self.emitted_wall_ms < 0):
            raise ValueError('emitted_wall_ms must be a non-negative number or None')


@runtime_checkable
class VoiceSystem(Protocol):
    """Exactly the team plan's interface. ``describe()`` is optional (see ``system_info``)."""
    name: str

    def reset(self, active_task: bool, reference_clock: str) -> None: ...

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]: ...

    def finish(self) -> list[Detection]: ...


# Extra per-trial context a system MAY accept as keyword arguments of reset(); it is passed only
# to systems whose reset() names it, so the plan's two-argument reset() keeps working.
OPTIONAL_RESET_CONTEXT = ('timezone', 'execution_phase')


def reset_for_trial(system: VoiceSystem, *, active_task: bool, reference_clock: str, **context: Any) -> None:
    unknown = set(context) - set(OPTIONAL_RESET_CONTEXT)
    if unknown:
        raise TypeError(f'unknown reset context {sorted(unknown)}')
    params = inspect.signature(system.reset).parameters
    takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    extra = {k: v for k, v in context.items() if takes_any or k in params}
    system.reset(active_task=active_task, reference_clock=reference_clock, **extra)


def system_info(system: VoiceSystem) -> dict[str, Any]:
    """``describe()`` if the system has it (model ids, weights commit, license, prompt, seed,
    decoding parameters, retry policy, device, local vs hosted), else just the name."""
    describe = getattr(system, 'describe', None)
    info = dict(describe()) if callable(describe) else {}
    info.setdefault('system', system.name)
    return info
