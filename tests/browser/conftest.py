"""Fixtures for real-browser tests: a live testbed server on 127.0.0.1 and headless Chromium.

Skips (with the reason recorded) when the optional Playwright extras or Chromium are missing:
    pip install -r requirements-execution.txt && python -m playwright install chromium
"""
import socket
import threading
import time

import pytest

try:
    from playwright.sync_api import sync_playwright
    _IMPORT_ERROR = None
except ImportError as exc:  # optional dependency
    sync_playwright = None
    _IMPORT_ERROR = exc


@pytest.fixture(scope='session')
def browser():
    if sync_playwright is None:
        pytest.skip(f'Playwright not installed ({_IMPORT_ERROR}); see requirements-execution.txt')
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True)
        except Exception as exc:  # browser binary missing
            pytest.skip(f'Chromium not available ({type(exc).__name__}); run: python -m playwright install chromium')
        yield b
        b.close()


@pytest.fixture(scope='session')
def live_testbed():
    import uvicorn

    from testbed.app import create_app
    from testbed.state import TestbedState

    state = TestbedState()
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(state), host='127.0.0.1', port=port, log_level='warning'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            pytest.fail('testbed server did not start')
        time.sleep(0.05)
    yield f'http://127.0.0.1:{port}', state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def testbed(live_testbed):
    """Returns (base_url, state, reset) where reset(scenario, seed=1) re-seeds the shared state."""
    base_url, state = live_testbed

    def reset(scenario='S1', seed=1):
        state.reset(seed, scenario)
        return state

    reset()
    return base_url, state, reset
