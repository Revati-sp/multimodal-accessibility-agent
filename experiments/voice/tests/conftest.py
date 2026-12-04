"""Shared fixtures: synthetic WAVs and manifests written to a temp folder (no real recordings)."""
import json
import math
import struct
import wave
from pathlib import Path

import pytest


def write_wav(path: Path, ms: int, *, rate: int = 16_000, channels: int = 1, width: int = 2) -> Path:
    """A quiet 440 Hz tone; content does not matter to these tests, only the format and length."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = rate * ms // 1000
    samples = [int(3000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)]
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        if width == 2:
            frame = b''.join(struct.pack('<' + 'h' * channels, *([s] * channels)) for s in samples)
        else:
            frame = bytes(n * channels * width)
        w.writeframes(frame)
    return path


def clip_line(**overrides):
    """A valid line in the team plan's format (no timezone: the default is used)."""
    line = {
        'clip_id': 'ap-0001', 'file': 'clips/ap-0001.wav', 'source': 'accesspilot',
        'category': 'stop_pause_active', 'speaker_id': 's01', 'active_task': True,
        'execution_phase': 'waiting_on_tool', 'reference_clock': '2026-12-01T10:00:00-08:00',
        'transcript': 'stop', 'gold_intent': 'STOP', 'gold_slots': {},
        'command_onset_ms': 400, 'command_offset_ms': 800, 'noise_condition': 'clean',
    }
    line.update(overrides)
    return line


@pytest.fixture
def make_manifest(tmp_path):
    """make_manifest([line, ...], wav_ms=2000) -> path; writes a WAV for every line's file."""
    def make(lines, *, wav_ms=2000, wav_kwargs=None, raw=None):
        root = tmp_path / 'manifests'
        for line in lines:
            if isinstance(line, dict) and isinstance(line.get('file'), str):
                target = root / line['file']
                if not target.exists():
                    write_wav(target, wav_ms, **(wav_kwargs or {}))
        path = root / 'manifest.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        text = raw if raw is not None else '\n'.join(json.dumps(line) for line in lines) + '\n'
        path.write_text(text)
        return path
    return make


@pytest.fixture
def ghost_system(monkeypatch):
    """Register 'GHOST', a system whose module does not exist, so 'not installed' behaviour is
    tested the same way whether or not M1/E1 and their model libraries are installed."""
    from experiments.voice import systems
    monkeypatch.setitem(systems.REGISTRY, 'GHOST', 'experiments.voice._no_such_system:Ghost')
    return 'GHOST'
