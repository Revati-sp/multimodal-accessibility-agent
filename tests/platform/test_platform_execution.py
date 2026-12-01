"""Gateway platform builds Disha's ExecutionService once at startup (no dispatch is wired yet)."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.gateway.main import app
from services.gateway.platform import Platform

ROOT = Path(__file__).resolve().parents[2]
pytest.importorskip('services.execution.factory', reason="Disha's execution factory not on this branch")


@pytest.fixture
def clean_env(monkeypatch):
    for name in ('DATABASE_URL', 'REDIS_URL', 'ACCESSPILOT_TESTBED_URL', 'ACCESSPILOT_ALLOW_IN_MEMORY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('MODEL_MODE', 'mock')
    return monkeypatch


def test_not_built_without_testbed_url(clean_env):
    platform = Platform.from_env()
    assert platform.execution_service is None and 'execution' not in platform.health()


def test_built_once_with_in_memory_dev_mode(clean_env):
    clean_env.setenv('ACCESSPILOT_TESTBED_URL', 'http://127.0.0.1:9')
    clean_env.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
    platform = Platform.from_env()
    service = platform.execution_service
    assert service is not None and set(service.routers) >= {'student_portal', 'mock_calendar'}
    assert service.sink is None                                   # no REDIS_URL -> no sink
    health = platform.health()['execution']
    assert health['status'] == 'unavailable' and health['testbed'] == 'unreachable'


def test_missing_database_fails_loudly(clean_env):
    clean_env.setenv('ACCESSPILOT_TESTBED_URL', 'http://127.0.0.1:9')
    with pytest.raises(ValueError, match='DATABASE_URL'):
        Platform.from_env()


def test_service_gets_the_redis_sink(clean_env):
    fakeredis = pytest.importorskip('fakeredis')
    import services.gateway.events as events
    fake = fakeredis.FakeRedis(decode_responses=True)
    clean_env.setattr(events, 'redis_from_env', lambda *a, **k: fake)
    clean_env.setenv('REDIS_URL', 'redis://unused')
    clean_env.setenv('ACCESSPILOT_TESTBED_URL', 'http://127.0.0.1:9')
    clean_env.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
    platform = Platform.from_env()
    assert platform.execution_service.sink is platform.event_sink
    assert platform.health()['execution']['event_sink'] == 'redis'


def test_ready_reports_reachable_testbed(clean_env):
    server = pytest.importorskip('testbed.server')
    with server.live_testbed() as (url, state):
        clean_env.setenv('ACCESSPILOT_TESTBED_URL', url)
        clean_env.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
        saved = app.state.platform
        try:
            app.state.platform = Platform.from_env()
            r = TestClient(app).get('/health/ready')
            assert r.status_code == 200
            assert r.json()['components']['execution']['testbed'] == 'reachable'
        finally:
            app.state.platform = saved


def test_unreachable_testbed_makes_ready_503(clean_env):
    clean_env.setenv('ACCESSPILOT_TESTBED_URL', 'http://127.0.0.1:9')
    clean_env.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
    saved = app.state.platform
    try:
        app.state.platform = Platform.from_env()
        assert TestClient(app).get('/health/ready').status_code == 503
    finally:
        app.state.platform = saved


def test_compose_runs_testbed_and_points_gateway_at_it():
    yaml = pytest.importorskip('yaml')
    services = yaml.safe_load((ROOT / 'infra' / 'compose.yaml').read_text())['services']
    assert services['testbed']['ports'] == ['127.0.0.1:8800:8800']
    gw = services['gateway']
    assert gw['environment']['ACCESSPILOT_TESTBED_URL'] == 'http://testbed:8800'
    assert gw['depends_on']['testbed']['condition'] == 'service_healthy'
    assert 'DATABASE_URL' in gw['environment']
    assert 'COPY testbed' in (ROOT / 'Dockerfile').read_text()
