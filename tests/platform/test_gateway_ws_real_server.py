"""/ws/session through a REAL uvicorn server (not TestClient), so a missing WebSocket library shows up.

TestClient speaks WebSocket by itself, which hid the bug where uvicorn answered /ws/session with 404
because no WebSocket library was installed. This test starts uvicorn on a free loopback port.
"""
import socket
import threading
import time

import pytest

websockets_client = pytest.importorskip('websockets.sync.client',
                                        reason='websockets not installed: pip install -r requirements-platform.txt')
uvicorn = pytest.importorskip('uvicorn')

from services.gateway.main import app  # noqa: E402
from services.gateway.platform import Platform  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('REDIS_URL', raising=False)
    monkeypatch.setenv('MODEL_MODE', 'mock')
    port = free_port()
    config = uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning', lifespan='on')
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not srv.started:
        if time.time() > deadline:
            pytest.fail('uvicorn did not start')
        time.sleep(0.05)
    yield port
    srv.should_exit = True
    thread.join(timeout=10)
    app.state.platform = Platform.disabled()


def test_real_uvicorn_accepts_websocket_and_applies_protocol(server):
    """Without Redis the gateway must ACCEPT the socket, read auth, then close with 4503.
    A 404 handshake rejection here means no WebSocket library is installed."""
    from websockets.exceptions import ConnectionClosed
    with websockets_client.connect(f'ws://127.0.0.1:{server}/ws/session', open_timeout=5) as ws:
        ws.send('{"type": "auth", "token": null}')
        with pytest.raises(ConnectionClosed) as info:
            ws.recv(timeout=5)
    assert info.value.rcvd is not None and info.value.rcvd.code == 4503


def test_real_uvicorn_bad_first_message_closes_4401(server):
    from websockets.exceptions import ConnectionClosed
    with websockets_client.connect(f'ws://127.0.0.1:{server}/ws/session', open_timeout=5) as ws:
        ws.send('{"type": "subscribe", "task_id": "x"}')
        with pytest.raises(ConnectionClosed) as info:
            ws.recv(timeout=5)
    assert info.value.rcvd.code == 4401
