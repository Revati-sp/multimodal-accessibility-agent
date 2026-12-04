"""M1 and M1-F for the runner.

Importing this module imports faster-whisper and webrtcvad. A missing library is
``NOT_RUN: module not found``. The model weights load on construction, not on import.
Tests construct ``m1_core.M1System`` with a fake recognizer and do not import this module.
Replaying recorded clips through this class is not a live end-to-end agent.
"""
from __future__ import annotations

import warnings

warnings.filterwarnings(
    'ignore',
    message='pkg_resources is deprecated',
    category=UserWarning,
)
import webrtcvad
from faster_whisper import WhisperModel
from faster_whisper import __version__ as whisper_version
import numpy as np

from experiments.voice.interface import FRAME_BYTES, SAMPLE_RATE
from experiments.voice.modular.m1_core import M1FullUtterance as _FullUtterance
from experiments.voice.modular.m1_core import M1System as _SegmentSystem

_LANGUAGE = 'en'


class FasterWhisperRecognizer:
    """faster-whisper ``small`` on 16 kHz mono PCM.

    M1 already split the stream, so it leaves ``vad_filter`` off. M1-F sends the whole clip and
    turns the model's own VAD on, so long silence is not transcribed.
    """

    def __init__(
        self,
        model_name: str = 'small',
        device: str = 'cpu',
        compute_type: str = 'int8',
        *,
        vad_filter: bool = False,
    ):
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.vad_filter = vad_filter
        self._model = WhisperModel(model_name, device=device, compute_type=compute_type)

    def transcribe(self, pcm: bytes) -> str:
        if not pcm:
            return ''
        audio = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        segments, _info = self._model.transcribe(
            audio,
            language=_LANGUAGE,
            vad_filter=self.vad_filter,
            beam_size=1,
            condition_on_previous_text=False,
        )
        return ' '.join(part.text.strip() for part in segments if part.text).strip()


def webrtc_is_speech(mode: int = 2):
    """20 ms frames only. A wrong size is a caller error, not silence."""
    if not 0 <= mode <= 3:
        raise ValueError('webrtcvad mode must be 0..3')
    vad = webrtcvad.Vad(mode)

    def is_speech(frame: bytes) -> bool:
        if len(frame) != FRAME_BYTES:
            raise ValueError(f'VAD frame must be {FRAME_BYTES} bytes, got {len(frame)}')
        return vad.is_speech(frame, SAMPLE_RATE)

    return is_speech


class M1System(_SegmentSystem):
    def __init__(self, recognizer=None, is_speech=None, *, vad_mode: int = 2, **kwargs):
        if recognizer is None:
            recognizer = FasterWhisperRecognizer(
                model_name=kwargs.get('model_name', 'small'),
                device=kwargs.get('device', 'cpu'),
                compute_type=kwargs.get('compute_type', 'int8'),
                vad_filter=False,
            )
        if is_speech is None:
            is_speech = webrtc_is_speech(vad_mode)
        kwargs.setdefault('version', whisper_version)
        kwargs.setdefault('vad_kind', f'webrtcvad mode {vad_mode}')
        kwargs.setdefault('device', getattr(recognizer, 'device', 'cpu'))
        kwargs.setdefault('compute_type', getattr(recognizer, 'compute_type', 'int8'))
        kwargs.setdefault('model_name', getattr(recognizer, 'model_name', 'small'))
        super().__init__(recognizer, is_speech, **kwargs)


class M1FullUtterance(_FullUtterance):
    def __init__(self, recognizer=None, **kwargs):
        if recognizer is None:
            recognizer = FasterWhisperRecognizer(
                model_name=kwargs.get('model_name', 'small'),
                device=kwargs.get('device', 'cpu'),
                compute_type=kwargs.get('compute_type', 'int8'),
                vad_filter=True,
            )
        kwargs.setdefault('version', whisper_version)
        kwargs.setdefault('vad_kind', 'faster-whisper vad_filter on the whole clip')
        kwargs.setdefault('device', getattr(recognizer, 'device', 'cpu'))
        kwargs.setdefault('compute_type', getattr(recognizer, 'compute_type', 'int8'))
        kwargs.setdefault('model_name', getattr(recognizer, 'model_name', 'small'))
        super().__init__(recognizer, **kwargs)
