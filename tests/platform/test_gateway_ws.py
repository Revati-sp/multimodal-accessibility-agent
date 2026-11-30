"""WebSocket /ws/session: auth, ownership scoping, replay, live events. Uses fakeredis."""
import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

fakeredis = pytest.importorskip('fakeredis', reason='fakeredis not installed: pip install -r requirements-platform.txt')

import services.gateway.ws as ws_module  # noqa: E402
from services.gateway.auth import AuthSettings, DevTokenSigner  # noqa: E402
from services.gateway.events import RedisStreamSink, task_stream  # noqa: E402
from services.gateway.main import app  # noqa: E402
from services.gateway.platform import Platform  # noqa: E402
from shared.schemas import TaskEvent  # noqa: E402

SECRET = 'test-secret-that-is-at-least-32-characters-long'


@pytest.fixture
def env():
    saved = (app.state.platform, app.state.auth_settings, app.state.token_signer)
    r = fakeredis.FakeRedis(decode_responses=True)
    app.state.platform = Platform(redis=r)
    app.state.auth_settings = AuthSettings(mode='optional', dev_tokens_enabled=True)
    app.state.token_signer = DevTokenSigner(SECRET)
    client = TestClient(app)
    yield client, r, RedisStreamSink(r)
    app.state.platform, app.state.auth_settings, app.state.token_signer = saved


def token(client, user):
    return client.post('/dev/token', json={'user_id': user}).json()['access_token']


def new_task(client, tok):
    r = client.post('/api/v1/tasks', json={'instruction': 'Calendar reminder'}, headers={'Authorization': f'Bearer {tok}'})
    return r.json()['task_id']


def ev(task_id, **payload):
    return TaskEvent(task_id=task_id, plan_version=1, kind='step.executed', payload=payload)


def close_code(ws):
    with pytest.raises(WebSocketDisconnect) as info:
        ws.receive_text()
    return info.value.code


def recv_event(ws):
    return TaskEvent.model_validate(ws.receive_json())     # every frame must be a valid TaskEvent


# ---- auth ------------------------------------------------------------------------------------
def test_first_message_must_be_auth(env):
    client, _, _ = env
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'subscribe', 'task_id': 'x'})
        assert close_code(ws) == 4401


def test_bad_token_rejected(env):
    client, _, _ = env
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': 'v1.bad.token'})
        assert close_code(ws) == 4401


def test_required_mode_needs_token(env):
    client, _, _ = env
    app.state.auth_settings = AuthSettings(mode='required', dev_tokens_enabled=True)
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': None})
        assert close_code(ws) == 4401


def test_auth_timeout(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setattr(ws_module, 'AUTH_TIMEOUT_S', 0.2)
    with client.websocket_connect('/ws/session') as ws:
        assert close_code(ws) == 4401


def test_invalid_json_and_oversized_messages(env):
    client, _, _ = env
    with client.websocket_connect('/ws/session') as ws:
        ws.send_text('{not json')
        assert close_code(ws) == 4400
    with client.websocket_connect('/ws/session') as ws:
        ws.send_text(json.dumps({'type': 'auth', 'token': 'x' * 5000}))
        assert close_code(ws) == 4400


def test_unavailable_without_redis(env):
    client, _, _ = env
    app.state.platform = Platform.disabled()
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': token(client, 'alice')})
        assert close_code(ws) == 4503


# ---- scoping ---------------------------------------------------------------------------------
def test_cannot_subscribe_to_other_users_task(env):
    client, _, sink = env
    bob_task = new_task(client, token(client, 'bob'))
    sink.publish(ev(bob_task))
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': token(client, 'alice')})
        ws.send_json({'type': 'subscribe', 'task_id': bob_task})
        assert close_code(ws) == 4404


def test_unknown_task_same_answer(env):
    client, _, _ = env
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': token(client, 'alice')})
        ws.send_json({'type': 'subscribe', 'task_id': 'does-not-exist'})
        assert close_code(ws) == 4404


def test_owner_gets_history_then_live_and_never_other_tasks(env):
    client, _, sink = env
    alice, bob = token(client, 'alice'), token(client, 'bob')
    a_task, b_task = new_task(client, alice), new_task(client, bob)
    first, second = ev(a_task, n=1), ev(a_task, n=2)
    sink.publish(first)
    sink.publish(ev(b_task, secret='bob-only'))
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': alice})
        ws.send_json({'type': 'subscribe', 'task_id': a_task})
        assert recv_event(ws).event_id == first.event_id         # replayed history
        sink.publish(ev(b_task, secret='bob-only-live'))         # must never reach alice
        sink.publish(second)
        got = recv_event(ws)
        assert got.event_id == second.event_id and got.task_id == a_task


def test_after_event_id_replays_only_newer(env):
    client, _, sink = env
    alice = token(client, 'alice')
    tid = new_task(client, alice)
    events = [ev(tid, n=i) for i in range(3)]
    for e in events:
        sink.publish(e)
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': alice})
        ws.send_json({'type': 'subscribe', 'task_id': tid, 'after_event_id': events[0].event_id})
        assert [recv_event(ws).event_id for _ in range(2)] == [events[1].event_id, events[2].event_id]


def test_duplicates_and_invalid_entries_not_forwarded(env):
    client, r, sink = env
    alice = token(client, 'alice')
    tid = new_task(client, alice)
    e1, e2 = ev(tid, n=1), ev(tid, n=2)
    sink.publish(e1)
    sink.publish(e1)                                           # duplicate delivery
    r.xadd(task_stream(tid), {'event': '{broken', 'event_id': 'bad', 'task_id': tid, 'kind': 'x'})
    sink.publish(e2)
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth', 'token': alice})
        ws.send_json({'type': 'subscribe', 'task_id': tid})
        assert [recv_event(ws).event_id for _ in range(2)] == [e1.event_id, e2.event_id]


def test_anonymous_optional_mode_sees_only_anonymous_tasks(env):
    client, _, sink = env
    anon_task = client.post('/api/v1/tasks', json={'instruction': 'x'}).json()['task_id']
    alice_task = new_task(client, token(client, 'alice'))
    e = ev(anon_task)
    sink.publish(e)
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth'})
        ws.send_json({'type': 'subscribe', 'task_id': anon_task})
        assert recv_event(ws).event_id == e.event_id
    with client.websocket_connect('/ws/session') as ws:
        ws.send_json({'type': 'auth'})
        ws.send_json({'type': 'subscribe', 'task_id': alice_task})
        assert close_code(ws) == 4404
