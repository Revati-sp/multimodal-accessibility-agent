"""Stage 5: model health in readiness, Ollama health probe, Compose safety rules."""
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from services.gateway.main import app
from services.gateway.platform import Platform
from services.model_router.providers import MockModelProvider, OllamaProvider
from services.model_router.router import ModelRouter

ROOT = Path(__file__).resolve().parents[2]


def ollama(handler, model='gemma4:e4b'):
    return OllamaProvider(model, client=httpx.Client(transport=httpx.MockTransport(handler)))


def tags(*names):
    return lambda request: httpx.Response(200, json={'models': [{'name': n} for n in names]})


def test_ollama_health_ok_missing_and_down():
    assert ollama(tags('gemma4:e4b')).health()['status'] == 'ok'
    missing = ollama(tags('qwen3.5:4b')).health()
    assert missing['status'] == 'unavailable' and missing['error'] == 'model_not_installed'

    def down(request):
        raise httpx.ConnectError('refused')
    assert ollama(down).health() == {'status': 'unavailable', 'provider': 'ollama', 'error': 'ConnectError'}


def test_router_mode_and_health():
    assert ModelRouter([MockModelProvider()]).mode == 'mock'
    live = ModelRouter([ollama(tags('gemma4:e4b'))])
    assert live.mode == 'live' and live.health()['status'] == 'ok'
    assert ModelRouter([ollama(tags())]).health()['status'] == 'unavailable'


@pytest.fixture
def client():
    yield TestClient(app)
    app.state.platform = Platform.disabled()


def test_ready_reports_live_model_and_503_when_model_missing(client):
    app.state.platform = Platform(model_router=ModelRouter([ollama(tags('gemma4:e4b'))]))
    body = client.get('/health/ready').json()
    assert body['model'] == 'live' and body['components']['model']['status'] == 'ok'
    app.state.platform = Platform(model_router=ModelRouter([ollama(tags())]))
    r = client.get('/health/ready')
    assert r.status_code == 503 and r.json()['components']['model']['providers'][0]['error'] == 'model_not_installed'


def test_ready_mock_model(client):
    app.state.platform = Platform(model_router=ModelRouter([MockModelProvider()]))
    body = client.get('/health/ready').json()
    assert body['model'] == 'mock' and body['status'] == 'ok'


# ---- Compose rules (static checks of the files) -----------------------------------------------
def load(name):
    yaml = pytest.importorskip('yaml', reason='PyYAML not installed: compose file checks skipped')
    return yaml.safe_load((ROOT / 'infra' / name).read_text())


def test_all_published_ports_are_loopback_only():
    for name in ('compose.yaml', 'compose.live.yaml'):
        for service, spec in (load(name).get('services') or {}).items():
            for port in spec.get('ports', []):
                assert str(port).startswith('127.0.0.1:'), f'{name}:{service} publishes {port} beyond loopback'


def test_gateway_waits_for_migrations_and_has_healthcheck():
    services = load('compose.yaml')['services']
    assert services['gateway']['depends_on']['migrate']['condition'] == 'service_completed_successfully'
    assert 'upgrade' in services['migrate']['command'] and 'healthcheck' in services['gateway']
    assert services['gateway']['environment']['MODEL_MODE'] == 'mock'          # default is mock


def test_live_override_has_no_hardcoded_secret():
    env = load('compose.live.yaml')['services']['gateway']['environment']
    assert env['MODEL_MODE'] == 'live'
    assert env['CLOUD_API_KEY'] == '${CLOUD_API_KEY:-}'                         # only from local .env
