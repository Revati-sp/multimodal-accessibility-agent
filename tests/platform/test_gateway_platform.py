"""Gateway platform wiring: request ids, log safety, readiness. No external services needed."""
import logging

import pytest
from fastapi.testclient import TestClient

from services.gateway.main import app
from services.gateway.observability import choose_request_id
from services.gateway.platform import Platform, is_ready


@pytest.fixture
def client():
    app.state.platform = Platform.disabled()
    yield TestClient(app)
    app.state.platform = Platform.disabled()


def test_request_id_generated_and_echoed(client):
    r = client.get('/health/live')
    rid = r.headers['x-request-id']
    assert len(rid) == 36  # uuid4


def test_safe_incoming_request_id_kept_unsafe_replaced(client):
    assert client.get('/health/live', headers={'X-Request-ID': 'frontend-abc123'}).headers['x-request-id'] == 'frontend-abc123'
    bad = client.get('/health/live', headers={'X-Request-ID': 'x' * 200}).headers['x-request-id']
    assert bad != 'x' * 200 and len(bad) == 36
    assert choose_request_id('has space in it') != 'has space in it'


def test_access_log_has_no_body_headers_or_query(client, caplog):
    from services.gateway.auth import DevTokenSigner
    saved = app.state.token_signer
    app.state.token_signer = DevTokenSigner('test-secret-that-is-at-least-32-characters-long')
    real_token = app.state.token_signer.issue('alice')       # a VALID token must not be logged either
    secret_instruction = 'remind me about my secret thesis meeting'
    try:
        with caplog.at_level(logging.INFO, logger='accesspilot.access'):
            r = client.post('/api/v1/tasks?token=supersecret', json={'instruction': secret_instruction},
                            headers={'Authorization': f'Bearer {real_token}', 'X-Request-ID': 'req-12345678'})
    finally:
        app.state.token_signer = saved
    assert r.status_code == 201
    text = '\n'.join(rec.getMessage() for rec in caplog.records if rec.name == 'accesspilot.access')
    assert 'POST /api/v1/tasks 201' in text and 'request_id=req-12345678' in text
    for leaked in ('supersecret', real_token, 'thesis', 'Bearer'):
        assert leaked not in text


def test_ready_in_mock_mode(client):
    r = client.get('/health/ready')
    assert r.status_code == 200
    body = r.json()
    assert body['status'] == 'ok' and body['mode'] == 'mock' and body['storage'] == 'in-memory'
    assert body['components'] == {'database': {'status': 'not_configured'}, 'redis': {'status': 'not_configured'}}


class FakeDb:
    def __init__(self, ok):
        self.ok, self.closed = ok, False

    def health(self):
        return {'status': 'ok'} if self.ok else {'status': 'unavailable', 'error': 'OperationalError'}

    def close(self):
        self.closed = True


def test_ready_503_when_configured_dependency_down(client):
    app.state.platform = Platform(db=FakeDb(ok=False))
    r = client.get('/health/ready')
    assert r.status_code == 503
    body = r.json()
    assert body['status'] == 'degraded' and body['components']['database']['status'] == 'unavailable'
    assert 'password' not in r.text.lower()


def test_ready_with_redis_and_db_ok(client):
    fakeredis = pytest.importorskip('fakeredis', reason='fakeredis not installed: pip install -r requirements-platform.txt')
    from services.gateway.events import RedisStreamSink
    r_client = fakeredis.FakeRedis(decode_responses=True)
    app.state.platform = Platform(db=FakeDb(ok=True), redis=r_client, event_sink=RedisStreamSink(r_client))
    r = client.get('/health/ready')
    assert r.status_code == 200
    assert r.json()['components']['redis'] == {'status': 'ok'}
    assert r.json()['components']['event_outbox'] == {'status': 'ok', 'queued': 0}


def test_is_ready_rules():
    assert is_ready({'a': {'status': 'ok'}, 'b': {'status': 'not_configured'}})
    assert not is_ready({'a': {'status': 'unavailable'}})


def test_lifespan_starts_with_nothing_configured(monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('REDIS_URL', raising=False)
    with TestClient(app) as c:
        assert c.get('/health/ready').status_code == 200
        assert c.post('/api/v1/tasks', json={'instruction': 'Calendar reminder'}).status_code == 201
    app.state.platform = Platform.disabled()


def test_flush_once_resends_queued_events():
    fakeredis = pytest.importorskip('fakeredis', reason='fakeredis not installed: pip install -r requirements-platform.txt')
    from shared.schemas import TaskEvent
    from services.gateway.events import GLOBAL_STREAM, InMemoryOutbox, RedisStreamSink
    r_client = fakeredis.FakeRedis(decode_responses=True)
    outbox = InMemoryOutbox()
    e = TaskEvent(task_id='t1', plan_version=1, kind='task.updated')
    outbox.add(e)                              # as if Redis had been down earlier
    platform = Platform(redis=r_client, event_sink=RedisStreamSink(r_client, outbox))
    assert platform.flush_once() == 1
    assert [f['event_id'] for _, f in r_client.xrange(GLOBAL_STREAM)] == [e.event_id]


def test_existing_task_routes_unchanged(client):
    v = client.post('/api/v1/tasks', json={'instruction': 'Calendar reminder'})
    tid = v.json()['task_id']
    assert client.get(f'/api/v1/tasks/{tid}').status_code == 200
    assert client.post('/api/v1/tasks', json={'instruction': 'x', 'mode': 'live'}).status_code == 501


def test_configure_logging_is_idempotent():
    from services.gateway.observability import configure_logging
    configure_logging()
    configure_logging()
    handlers = [h for h in logging.getLogger('accesspilot').handlers if h.name == 'accesspilot-stderr']
    assert len(handlers) == 1
