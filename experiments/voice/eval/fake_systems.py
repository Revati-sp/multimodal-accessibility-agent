"""Fake voice systems with known behaviour, used to test the runner and scorer without any model.

These are test doubles, never research results. ``OracleSystem`` reads the gold labels, which no
real system may do: the runner hands a clip to a system only through ``prime(clip)`` and only when
the system sets ``is_test_double = True``. Reports must label these rows as fakes.
"""
from __future__ import annotations

import time
from typing import Any, Iterable

from experiments.voice.interface import Detection
from experiments.voice.manifest import Clip


class _Base:
    name = 'FAKE'
    is_test_double = True

    def __init__(self) -> None:
        self._clip: Clip | None = None
        self._fed_ms: float = 0

    def prime(self, clip: Clip) -> None:
        self._clip = clip

    def reset(self, active_task: bool, reference_clock: str) -> None:
        self._fed_ms = 0
        self._active_task = active_task

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        self._fed_ms = audio_end_ms
        return []

    def finish(self) -> list[Detection]:
        return []

    def describe(self) -> dict[str, Any]:
        return {'system': self.name, 'kind': 'test double (not a model)'}


class OracleSystem(_Base):
    """Perfect answers. A control command is reported ``delay_ms`` after the labelled end of the
    command word (at the first frame end at or after that point); every other clip is answered in
    ``finish``, like a whole-utterance system. The scorer must report exactly this."""
    name = 'ORACLE'

    def __init__(self, delay_ms: float = 300) -> None:
        super().__init__()
        if delay_ms < 0:
            raise ValueError('delay_ms must be >= 0')
        self.delay_ms = delay_ms
        self._done = False

    def reset(self, active_task: bool, reference_clock: str) -> None:
        super().reset(active_task, reference_clock)
        self._done = False

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        super().feed(pcm_frame, audio_end_ms)
        clip = self._clip
        if self._done or clip is None or not clip.has_command:
            return []
        if audio_end_ms >= clip.command_offset_ms + self.delay_ms:
            self._done = True
            return [self._answer(audio_end_ms)]
        return []

    def finish(self) -> list[Detection]:
        if self._done or self._clip is None:
            return []
        self._done = True
        return [self._answer(self._fed_ms)]

    def _answer(self, audio_end_ms: float) -> Detection:
        clip = self._clip
        return Detection(audio_end_ms=audio_end_ms, intent=clip.gold_intent, slots=dict(clip.gold_slots),
                         transcript=clip.transcript, is_final=True, raw='oracle')

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), 'delay_ms': self.delay_ms}


class AlwaysStopSystem(_Base):
    """Says STOP on the first frame of every clip: worst case for false stops."""
    name = 'ALWAYS_STOP'

    def reset(self, active_task: bool, reference_clock: str) -> None:
        super().reset(active_task, reference_clock)
        self._said = False

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        super().feed(pcm_frame, audio_end_ms)
        if self._said:
            return []
        self._said = True
        return [Detection(audio_end_ms=audio_end_ms, intent='STOP')]


class SilentSystem(_Base):
    """Never says anything: every command is missed."""
    name = 'SILENT'


class SlowSystem(_Base):
    """Wraps another system and sleeps ``sleep_ms`` per frame. With sleep_ms > 20 it runs slower
    than real time, so in real-time replay its wall-clock latency must grow."""
    name = 'SLOW'

    def __init__(self, inner: _Base | None = None, sleep_ms: float = 50.0) -> None:
        super().__init__()
        self.inner = inner if inner is not None else OracleSystem(delay_ms=0)
        self.sleep_ms = sleep_ms
        self.name = f'SLOW({self.inner.name})'

    def prime(self, clip: Clip) -> None:
        self.inner.prime(clip)

    def reset(self, active_task: bool, reference_clock: str) -> None:
        self.inner.reset(active_task, reference_clock)

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        time.sleep(self.sleep_ms / 1000)
        return self.inner.feed(pcm_frame, audio_end_ms)

    def finish(self) -> list[Detection]:
        return self.inner.finish()

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), 'sleep_ms': self.sleep_ms, 'inner': self.inner.describe()}


class RaisingSystem(_Base):
    """Wraps another system and raises on the listed clips: one bad clip must not stop a run."""
    name = 'RAISING'

    def __init__(self, fail_on: Iterable[str], inner: _Base | None = None) -> None:
        super().__init__()
        self.fail_on = frozenset(fail_on)
        self.inner = inner if inner is not None else OracleSystem(delay_ms=0)

    def prime(self, clip: Clip) -> None:
        super().prime(clip)
        self.inner.prime(clip)

    def reset(self, active_task: bool, reference_clock: str) -> None:
        self.inner.reset(active_task, reference_clock)

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        if self._clip is not None and self._clip.clip_id in self.fail_on:
            raise RuntimeError(f'injected failure on {self._clip.clip_id}')
        return self.inner.feed(pcm_frame, audio_end_ms)

    def finish(self) -> list[Detection]:
        return self.inner.finish()
