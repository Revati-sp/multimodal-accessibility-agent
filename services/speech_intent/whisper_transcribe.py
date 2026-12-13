"""Transcribe one microphone clip with the M1-F recognizer.

This module does not modify the research M1 or M1-F classes. It calls
``FasterWhisperRecognizer`` the same way M1-F does: the whole utterance, with
faster-whisper's own VAD filter on. It never plans, stores a task, or calls a calendar.

``faster_whisper`` is imported only when a real recognizer is constructed. Tests inject a fake.
"""
from __future__ import annotations

import logging
import time
from typing import Protocol

from pydantic import BaseModel

SAMPLE_RATE = 16_000
SAMPLE_WIDTH = 2
MAX_SECONDS = 60
MIN_SECONDS = 0.1
MAX_PCM_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * MAX_SECONDS
MIN_PCM_BYTES = int(SAMPLE_RATE * SAMPLE_WIDTH * MIN_SECONDS)
MAX_UPLOAD_BYTES = MAX_PCM_BYTES + 4096
MODEL_ID = 'faster-whisper-small'

log = logging.getLogger('services.gateway.speech')


class AudioRejected(ValueError):
    """The upload is not usable audio. Safe to show to the caller."""


class RecognizerUnavailable(RuntimeError):
    """The local model could not run. The message is safe to show; it has no audio in it."""


class TranscriptResponse(BaseModel):
    transcript: str
    model: str
    audio_ms: float
    latency_ms: float


class Recognizer(Protocol):
    def transcribe(self, pcm: bytes) -> str:
        """Return the words in this 16 kHz mono 16-bit PCM. Empty means silence."""


def build_m1f_recognizer() -> Recognizer:
    """The same weights and VAD setting as M1-F. Loaded on first use, not at import."""
    try:
        from experiments.voice.modular.m1 import FasterWhisperRecognizer
    except ImportError as exc:
        raise RecognizerUnavailable('faster-whisper is not installed') from exc
    try:
        recognizer = FasterWhisperRecognizer(
            model_name='small', device='cpu', compute_type='int8', vad_filter=True,
        )
    except Exception as exc:
        log.warning('whisper model could not be loaded: %s', type(exc).__name__)
        raise RecognizerUnavailable('the local Whisper model could not be loaded') from exc
    return recognizer


def recognizer_for(app: object) -> Recognizer:
    """Use a recognizer already placed on the app (tests), or build the M1-F one once."""
    state = getattr(app, 'state', None)
    current = getattr(state, 'speech_recognizer', None) if state is not None else None
    if current is not None:
        return current
    recognizer = build_m1f_recognizer()
    if state is not None:
        state.speech_recognizer = recognizer
    return recognizer


def transcribe_body(body: bytes, content_type: str, recognizer: Recognizer) -> TranscriptResponse:
    """Validate one upload and transcribe it. Does not store the audio."""
    pcm = pcm_from_upload(body, content_type)
    started = time.perf_counter()
    try:
        text = recognizer.transcribe(pcm)
    except RecognizerUnavailable:
        raise
    except Exception as exc:
        log.warning('transcription failed: %s', type(exc).__name__)
        raise RecognizerUnavailable('transcription failed') from exc
    if not isinstance(text, str):
        raise RecognizerUnavailable('transcription failed')
    elapsed_ms = (time.perf_counter() - started) * 1000
    return TranscriptResponse(
        transcript=text.strip(),
        model=model_identifier(recognizer),
        audio_ms=round(len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH) * 1000, 1),
        latency_ms=round(elapsed_ms, 1),
    )


def model_identifier(recognizer: Recognizer) -> str:
    explicit = getattr(recognizer, 'model_id', None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    name = getattr(recognizer, 'model_name', 'small')
    return f'faster-whisper-{name}' if isinstance(name, str) and name else MODEL_ID


def pcm_from_upload(body: bytes, content_type: str) -> bytes:
    if len(body) > MAX_UPLOAD_BYTES:
        raise AudioRejected(f'audio is larger than {MAX_SECONDS} seconds')
    media = content_type.split(';', 1)[0].strip().lower()
    if media in ('audio/wav', 'audio/x-wav', 'audio/wave') or body[:4] == b'RIFF':
        pcm = _wav_to_pcm(body)
    elif media in ('application/octet-stream', 'audio/l16', 'audio/pcm'):
        pcm = body
    else:
        raise AudioRejected('audio must be 16 kHz mono 16-bit WAV or raw PCM')
    return _check_pcm(pcm)


def _check_pcm(pcm: bytes) -> bytes:
    if len(pcm) % SAMPLE_WIDTH != 0:
        raise AudioRejected('PCM length must be an even number of bytes')
    if len(pcm) < MIN_PCM_BYTES:
        raise AudioRejected('audio is too short')
    if len(pcm) > MAX_PCM_BYTES:
        raise AudioRejected(f'audio is larger than {MAX_SECONDS} seconds')
    return pcm


def _wav_to_pcm(data: bytes) -> bytes:
    if len(data) < 44 or data[0:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise AudioRejected('not a WAV file')
    offset = 12
    fmt: tuple[int, int, int, int] | None = None
    pcm: bytes | None = None
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        size = int.from_bytes(data[offset + 4:offset + 8], 'little')
        start = offset + 8
        end = start + size
        if end > len(data):
            raise AudioRejected('WAV chunk is truncated')
        payload = data[start:end]
        if chunk_id == b'fmt ' and len(payload) >= 16:
            fmt = (
                int.from_bytes(payload[0:2], 'little'),
                int.from_bytes(payload[2:4], 'little'),
                int.from_bytes(payload[4:8], 'little'),
                int.from_bytes(payload[14:16], 'little'),
            )
        elif chunk_id == b'data':
            pcm = payload
        offset = end + (size % 2)
    if fmt != (1, 1, SAMPLE_RATE, 16):
        raise AudioRejected('WAV must be 16 kHz mono 16-bit PCM')
    if pcm is None:
        raise AudioRejected('WAV has no audio data')
    return pcm
