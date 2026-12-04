"""What one trial (one system on one clip, one repeat) produced, before scoring."""
from __future__ import annotations

from dataclasses import dataclass, field

from experiments.voice.interface import Detection
from experiments.voice.manifest import Clip

OK, ERROR, NOT_RUN = 'OK', 'ERROR', 'NOT_RUN'


@dataclass
class TrialResult:
    clip: Clip
    system: str
    repeat: int
    status: str                        # OK | ERROR | NOT_RUN
    mode: str                          # realtime | virtual
    test_double: bool = False
    system_version: str = ''
    inference: str = ''                # local | hosted | '' (unknown) — from describe()
    error: str | None = None           # ERROR: exception type and message; NOT_RUN: the reason
    detections: list[Detection] = field(default_factory=list)  # stamped with emitted_wall_ms
    frames: int = 0
    processing_ms: float = 0.0         # time spent inside feed()/finish()
    wall_total_ms: float = 0.0         # playback start -> finish() returned
    max_queue_lag_ms: float = 0.0      # how far behind real time the system fell (realtime mode)
