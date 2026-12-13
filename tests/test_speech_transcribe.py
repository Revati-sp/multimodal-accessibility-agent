"""POST /api/v1/speech/transcribe. No model download and no task creation."""
import ast
import inspect
import struct

from fastapi.testclient import TestClient

from services.gateway.main import app
from services.speech_intent import whisper_transcribe as asr

client = TestClient(app)


class FakeRecognizer:
    def __init__(self, text='Read my assignment deadline', fail=False):
        self.text = text
        self.fail = fail
        self.calls = 0
        self.model_id = 'faster-whisper-small'

    def transcribe(self, pcm: bytes) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError('model crashed')
        assert pcm
        return self.text


def _wav(n_samples: int, rate: int = 16000, channels: int = 1, bits: int = 16) -> bytes:
    pcm = b'\x00\x01' * n_samples
    header = struct.pack('<HHIIHH', 1, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    fmt = b'fmt ' + struct.pack('<I', 16) + header
    data = b'data' + struct.pack('<I', len(pcm)) + pcm
    body = b'WAVE' + fmt + data
    return b'RIFF' + struct.pack('<I', len(body)) + body


def _use(recognizer):
    app.state.speech_recognizer = recognizer


def _clear():
    app.state.speech_recognizer = None


def test_module_does_not_import_faster_whisper_at_import():
    tree = ast.parse(inspect.getsource(asr))
    imported = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert 'faster_whisper' not in imported
    assert not any(name.endswith('m1') for name in imported)


def test_transcribe_returns_transcript_and_does_not_create_a_task():
    created = []
    store = app.state.task_store
    real = store.create

    def guard(*args, **kwargs):
        created.append(args)
        return real(*args, **kwargs)

    store.create = guard
    recognizer = FakeRecognizer()
    _use(recognizer)
    try:
        response = client.post(
            '/api/v1/speech/transcribe',
            content=_wav(1600),
            headers={'Content-Type': 'audio/wav'},
        )
        assert response.status_code == 200
        body = response.json()
        assert body['transcript'] == 'Read my assignment deadline'
        assert body['model'] == 'faster-whisper-small'
        assert body['audio_ms'] == 100.0
        assert body['latency_ms'] >= 0
        assert recognizer.calls == 1
        assert created == []
    finally:
        store.create = real
        _clear()


def test_rejects_invalid_format_without_calling_the_recognizer():
    recognizer = FakeRecognizer()
    _use(recognizer)
    try:
        response = client.post(
            '/api/v1/speech/transcribe',
            content=b'not audio',
            headers={'Content-Type': 'text/plain'},
        )
        assert response.status_code == 422
        assert recognizer.calls == 0
    finally:
        _clear()


def test_rejects_wrong_wav_rate():
    recognizer = FakeRecognizer()
    _use(recognizer)
    try:
        response = client.post(
            '/api/v1/speech/transcribe',
            content=_wav(1600, rate=44100),
            headers={'Content-Type': 'audio/wav'},
        )
        assert response.status_code == 422
        assert '16 kHz' in response.json()['detail']
        assert recognizer.calls == 0
    finally:
        _clear()


def test_rejects_short_and_oversized_audio():
    recognizer = FakeRecognizer()
    _use(recognizer)
    try:
        short = client.post(
            '/api/v1/speech/transcribe',
            content=_wav(100),
            headers={'Content-Type': 'audio/wav'},
        )
        assert short.status_code == 422
        assert short.json()['detail'] == 'audio is too short'
        oversized = client.post(
            '/api/v1/speech/transcribe',
            content=b'\x00' * (asr.MAX_UPLOAD_BYTES + 1),
            headers={'Content-Type': 'application/octet-stream'},
        )
        assert oversized.status_code == 422
        assert 'larger than 60 seconds' in oversized.json()['detail']
        assert recognizer.calls == 0
    finally:
        _clear()


def test_recognizer_failure_is_503_and_creates_no_task():
    created = []
    store = app.state.task_store
    real = store.create
    store.create = lambda *args, **kwargs: created.append(args) or real(*args, **kwargs)
    _use(FakeRecognizer(fail=True))
    try:
        response = client.post(
            '/api/v1/speech/transcribe',
            content=_wav(1600),
            headers={'Content-Type': 'audio/wav'},
        )
        assert response.status_code == 503
        assert response.json()['detail'] == 'transcription failed'
        assert created == []
    finally:
        store.create = real
        _clear()
