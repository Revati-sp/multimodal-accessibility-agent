"""Run the mock testbed as a real HTTP server on 127.0.0.1 in a background thread."""
from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from typing import Iterator

import uvicorn

from .app import create_app
from .state import TestbedState


@contextmanager
def live_testbed(state: TestbedState | None = None, *, startup_timeout: float = 10.0) -> Iterator[tuple[str, TestbedState]]:
    state = state or TestbedState()
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(state), host='127.0.0.1', port=port, log_level='warning'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + startup_timeout
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError('testbed server did not start')
        time.sleep(0.05)
    try:
        yield f'http://127.0.0.1:{port}', state
    finally:
        server.should_exit = True
        thread.join(timeout=5)
