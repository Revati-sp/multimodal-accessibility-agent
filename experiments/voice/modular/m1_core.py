"""Segment a clip, transcribe it, and apply the intent rules.

No speech model is imported here. ``m1.py`` supplies faster-whisper. Tests pass a fake
recognizer. This is a replay of recorded frames, not a live agent.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import subprocess
from typing import Callable, Protocol

from experiments.voice.interface import FRAME_BYTES, Detection
from services.speech_intent.dates import resolve_when
from services.speech_intent.intent import parse_text

DEFAULT_TIMEZONE = 'America/Los_Angeles'
HANGOVER_FRAMES = 15  # 300 ms of silence closes a segment
START_FRAMES = 2      # 40 ms of speech opens one
_ACTIVE_ID = 'm1-active'
_WEIGHTS = 'Systran/faster-whisper-small'


class Recognizer(Protocol):
    def transcribe(self, pcm: bytes) -> str:
        """Return the words heard in this PCM. Empty means no decision."""


class HangoverSegmenter:
    """Close a speech segment after ``hangover_frames`` of non-speech."""

    def __init__(self, is_speech: Callable[[bytes], bool], *, hangover_frames: int, start_frames: int):
        if hangover_frames < 1 or start_frames < 1:
            raise ValueError('hangover_frames and start_frames must be >= 1')
        self._is_speech = is_speech
        self.hangover_frames = hangover_frames
        self.start_frames = start_frames
        self.reset()

    def reset(self) -> None:
        self._in_speech = False
        self._voiced = 0
        self._silence = 0
        self._buf = bytearray()

    def push(self, frame: bytes, audio_end_ms: float) -> tuple[bytes, float] | None:
        speech = bool(self._is_speech(frame))
        if not self._in_speech:
            if not speech:
                self._voiced = 0
                self._buf.clear()
                return None
            self._voiced += 1
            self._buf.extend(frame)
            if self._voiced >= self.start_frames:
                self._in_speech = True
                self._silence = 0
            return None
        self._buf.extend(frame)
        if speech:
            self._silence = 0
            return None
        self._silence += 1
        if self._silence < self.hangover_frames:
            return None
        return self._close(audio_end_ms)

    def flush(self, audio_end_ms: float) -> tuple[bytes, float] | None:
        """A clip that ends while speech is still open has no trailing silence."""
        if not self._in_speech or not self._buf:
            self.reset()
            return None
        return self._close(audio_end_ms)

    def _close(self, audio_end_ms: float) -> tuple[bytes, float]:
        pcm = bytes(self._buf)
        self.reset()
        return pcm, audio_end_ms


class M1System:
    """VAD splits the stream. Each finished segment is transcribed and classified in ``feed``."""

    name = 'M1'
    answers = 'segment'

    def __init__(
        self,
        recognizer: Recognizer,
        is_speech: Callable[[bytes], bool] | None = None,
        *,
        hangover_frames: int = HANGOVER_FRAMES,
        start_frames: int = START_FRAMES,
        version: str = 'not-loaded',
        model_name: str = 'small',
        weights: str = _WEIGHTS,
        model_license: str = 'MIT',
        device: str = 'cpu',
        compute_type: str = 'int8',
        vad_kind: str = 'injected',
    ):
        if self.answers == 'segment' and is_speech is None:
            raise ValueError('is_speech is required')
        self._recognizer = recognizer
        self._is_speech = is_speech
        self.hangover_frames = hangover_frames
        self.start_frames = start_frames
        self.version = version
        self.model_name = model_name
        self.weights = weights
        self.model_license = model_license
        self.device = device
        self.compute_type = compute_type
        self.vad_kind = vad_kind
        self._segmenter = HangoverSegmenter(
            is_speech or (lambda _frame: False),
            hangover_frames=hangover_frames,
            start_frames=start_frames,
        )
        self.reset(False, '1970-01-01T00:00:00+00:00')

    def reset(
        self,
        active_task: bool,
        reference_clock: str,
        timezone: str | None = None,
        execution_phase: str | None = None,
    ) -> None:
        self._active = bool(active_task)
        self._clock = reference_clock
        self._phase = execution_phase
        if timezone:
            self._timezone = timezone
            self._timezone_defaulted = False
        else:
            self._timezone = DEFAULT_TIMEZONE
            self._timezone_defaulted = True
        self._segmenter.reset()
        self._pcm = bytearray()
        self._last_ms = 0.0

    def feed(self, pcm_frame: bytes, audio_end_ms: float) -> list[Detection]:
        self._last_ms = audio_end_ms
        if self.answers == 'finish':
            self._pcm.extend(pcm_frame)
            return []
        closed = self._segmenter.push(pcm_frame, audio_end_ms)
        if closed is None:
            return []
        return self._decide(*closed)

    def finish(self) -> list[Detection]:
        if self.answers == 'finish':
            if not self._pcm:
                return []
            pcm = bytes(self._pcm)
            self._pcm.clear()
            return self._decide(pcm, self._last_ms)
        closed = self._segmenter.flush(self._last_ms)
        if closed is None:
            return []
        return self._decide(*closed)

    def describe(self) -> dict:
        vad = {
            'kind': self.vad_kind,
            'frame_ms': 20,
            'frame_bytes': FRAME_BYTES,
        }
        if self.answers == 'segment':
            vad['hangover_frames'] = self.hangover_frames
            vad['start_frames'] = self.start_frames
        return {
            'system': self.name,
            'version': self.version,
            'model': self.model_name,
            'weights': self.weights,
            'license': self.model_license,
            'inference': 'local',
            'device': self.device,
            'compute_type': self.compute_type,
            'vad': vad,
            'rules': 'services.speech_intent.intent.parse_text',
            'rules_commit': rules_commit(),
            'slots': (
                'date, time, and remind_offset_minutes when resolve_when succeeds; '
                'person is not extracted; a failed resolution leaves slots empty'
            ),
            'timezone_default': DEFAULT_TIMEZONE,
            'local': True,
        }

    def _decide(self, pcm: bytes, audio_end_ms: float) -> list[Detection]:
        if not pcm:
            return []
        text = self._recognizer.transcribe(pcm)
        if not isinstance(text, str) or not text.strip():
            return []
        text = text.strip()
        parsed = parse_text(text, active_task_id=_ACTIVE_ID if self._active else None)
        slots, slot_note = _slots(text, self._clock, self._timezone)
        raw = (
            f'text={text}; rule={parsed.kind}; bound={str(parsed.bound).lower()}; '
            f'timezone={self._timezone}; defaulted={str(self._timezone_defaulted).lower()}; {slot_note}'
        )
        if self._phase:
            raw += f'; execution_phase={self._phase}'
        return [Detection(
            audio_end_ms=audio_end_ms,
            intent=parsed.kind,
            slots=slots,
            transcript=text,
            is_final=True,
            raw=raw,
        )]


class M1FullUtterance(M1System):
    """Same recognizer and rules. The whole clip is answered once, in ``finish``."""

    name = 'M1-F'
    answers = 'finish'


def rules_commit() -> str:
    root = Path(__file__).resolve().parents[3]
    try:
        return subprocess.check_output(
            ['git', 'rev-parse', '--short', 'HEAD'],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip() or 'unknown'
    except (OSError, subprocess.SubprocessError):
        return 'unknown'


def _slots(text: str, clock_text: str, timezone: str) -> tuple[dict, str]:
    try:
        clock = datetime.fromisoformat(clock_text)
    except (TypeError, ValueError):
        return {}, 'slots=omitted; clock=unparsed'
    resolution = resolve_when(text, clock=clock, timezone=timezone)
    if not resolution.ok:
        reason = ','.join(resolution.errors) or 'unresolved'
        return {}, f'slots=omitted; resolver={reason}'
    slots: dict = {}
    if resolution.date is not None:
        slots['date'] = resolution.date.isoformat()
    if resolution.time is not None:
        slots['time'] = resolution.time.strftime('%H:%M')
    if resolution.remind_offset_minutes is not None:
        slots['remind_offset_minutes'] = resolution.remind_offset_minutes
    return slots, 'slots=resolved'
