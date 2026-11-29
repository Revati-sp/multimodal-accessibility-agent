"""Fixtures for real-browser tests: a live testbed server on 127.0.0.1 and headless Chromium.

Skips (with the reason recorded) when the optional Playwright extras or Chromium are missing:
    pip install -r requirements-execution.txt && python -m playwright install chromium
"""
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
    from testbed.server import live_testbed as run

    with run() as (base_url, state):
        yield base_url, state


@pytest.fixture
def testbed(live_testbed):
    """Returns (base_url, state, reset) where reset(scenario, seed=1) re-seeds the shared state."""
    base_url, state = live_testbed

    def reset(scenario='S1', seed=1):
        state.reset(seed, scenario)
        return state

    reset()
    return base_url, state, reset
