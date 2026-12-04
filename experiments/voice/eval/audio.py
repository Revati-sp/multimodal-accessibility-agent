"""Read clips as the exact frames every system is fed.

Only 16 kHz mono 16-bit PCM WAV is accepted. Anything else is rejected, never converted here:
conversion changes the audio, so it is a separate, explicit step (``eval/convert.py``).
Frames are read one at a time, so long clips are not loaded whole.
"""
from __future__ import annotations

import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from experiments.voice.interface import FRAME_BYTES, FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE, SAMPLE_WIDTH


class AudioFormatError(ValueError):
    pass


@dataclass(frozen=True)
class AudioInfo:
    rate: int
    channels: int
    width: int      # bytes per sample
    samples: int    # per channel

    @property
    def duration_ms(self) -> int:
        return self.samples * 1000 // self.rate

    @property
    def is_target(self) -> bool:
        return (self.rate, self.channels, self.width) == (SAMPLE_RATE, 1, SAMPLE_WIDTH)

    def describe(self) -> str:
        return f'{self.rate} Hz, {self.channels} ch, {8 * self.width}-bit'


def read_info(path: str | Path) -> AudioInfo:
    path = Path(path)
    if not path.is_file():
        raise AudioFormatError(f'audio not found: {path.name}')
    try:
        with wave.open(str(path), 'rb') as w:
            return AudioInfo(w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise AudioFormatError(f'{path.name}: not a PCM WAV ({exc})') from None


def check_target(path: str | Path) -> AudioInfo:
    """The clip's info if it is 16 kHz mono 16-bit with at least one sample, else AudioFormatError."""
    info = read_info(path)
    if not info.is_target:
        raise AudioFormatError(f'{Path(path).name}: {info.describe()}; need {SAMPLE_RATE} Hz mono 16-bit '
                               '(convert explicitly with eval/convert.py, never in the runner)')
    if info.samples == 0:
        raise AudioFormatError(f'{Path(path).name}: no audio')
    return info


def frame_count(samples: int) -> int:
    return -(-samples // FRAME_SAMPLES)  # ceil: the last partial frame is padded, not dropped


def iter_frames(path: str | Path, *, expected_ms: int | None = None) -> Iterator[tuple[int, bytes]]:
    """Yield (audio_end_ms, frame) for consecutive 20 ms frames.

    ``audio_end_ms`` is the frame's END (20, 40, 60, ...): the audio a system has consumed once it
    has this frame, which is what ``VoiceSystem.feed`` receives. For the zero-padded last frame it
    is the padded end (a multiple of 20 ms), not the clip's true duration.

    Every frame is exactly FRAME_BYTES; the last one is zero-padded. ``expected_ms`` (the duration
    recorded when the manifest was loaded) guards against the file changing between load and run.
    """
    info = check_target(path)
    if expected_ms is not None and info.duration_ms != expected_ms:
        raise AudioFormatError(f'{Path(path).name}: now {info.duration_ms} ms, manifest said {expected_ms} ms '
                               '(file changed after the manifest was loaded)')
    with wave.open(str(path), 'rb') as w:
        for index in range(frame_count(info.samples)):
            chunk = w.readframes(FRAME_SAMPLES)
            if len(chunk) < FRAME_BYTES:
                if index != frame_count(info.samples) - 1:
                    raise AudioFormatError(f'{Path(path).name}: truncated at frame {index}')
                chunk += bytes(FRAME_BYTES - len(chunk))
            yield (index + 1) * FRAME_MS, chunk
