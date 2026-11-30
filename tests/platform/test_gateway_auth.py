"""Dev auth + task ownership at the gateway. No external services needed."""
import logging

import pytest
from fastapi.testclient import TestClient

from services.gateway.auth import ANONYMOUS_USER, AuthSettings, DevTokenSigner, TokenError
from services.gateway.main import app

SECRET = 'test-secret-that-is-at-least-32-characters-long'


@pytest.fixture
def client():
    saved = (app.state.auth_settings, app.state.token_signer)
    app.state.auth_settings = AuthSettings(mode='optional', dev_tokens_enabled=True)
    app.state.token_signer = DevTokenSigner(SECRET)
    yield TestClient(app)
    app.state.auth_settings, app.state.token_signer = saved


def token(c, user):
    r = c.post('/dev/token', json={'user_id': user})
    assert r.status_code == 200
    return r.json()['access_token']


def auth(t):
    return {'Authorization': f'Bearer {t}'}


def create(c, headers=None, **extra):
    r = c.post('/api/v1/tasks', json={'instruction': 'Calendar reminder', **extra}, headers=headers or {})
    assert r.status_code == 201, r.text
    return r.json()['task_id']


# ---- signer --------------------------------------------------------------------------------
def test_signer_roundtrip_expiry_and_tamper():
    s = DevTokenSigner(SECRET, ttl_s=60)
    t = s.issue('alice', now=1000)
    assert s.verify(t, now=1030).user_id == 'alice'
    with pytest.raises(TokenError, match='expired'):
        s.verify(t, now=1061)
    head, claims, sig = t.split('.')
    forged = DevTokenSigner('another-secret-that-is-at-least-32-chars').issue('alice', now=1000)
    with pytest.raises(TokenError, match='bad_signature'):
        s.verify(f'{head}.{forged.split(".")[1]}.{sig}', now=1030)
    with pytest.raises(TokenError, match='bad_signature'):
        s.verify(forged, now=1030)
    with pytest.raises(TokenError, match='malformed'):
        s.verify('garbage', now=1030)


def test_signer_rejects_short_secret_and_bad_user_ids():
    with pytest.raises(ValueError):
        DevTokenSigner('short')
    s = DevTokenSigner(SECRET)
    for bad in ('', 'Alice', 'a b', 'x' * 33, ANONYMOUS_USER):
        with pytest.raises(ValueError):
            s.issue(bad)


# ---- dev token endpoint ---------------------------------------------------------------------
def test_dev_token_endpoint_disabled_outside_dev(client):
    app.state.auth_settings = AuthSettings(mode='optional', dev_tokens_enabled=False)
    assert client.post('/dev/token', json={'user_id': 'alice'}).status_code == 404


def test_dev_token_rejects_bad_user_id(client):
    assert client.post('/dev/token', json={'user_id': 'Robert; DROP'}).status_code == 422


# ---- ownership ------------------------------------------------------------------------------
def test_owner_can_use_task_other_user_gets_404(client):
    alice, bob = token(client, 'alice'), token(client, 'bob')
    tid = create(client, auth(alice))
    assert client.get(f'/api/v1/tasks/{tid}', headers=auth(alice)).status_code == 200
    for method, path, body in [
        ('get', f'/api/v1/tasks/{tid}', None),
        ('get', f'/api/v1/tasks/{tid}/journal', None),
        ('get', f'/api/v1/tasks/{tid}/summary', None),
        ('post', f'/api/v1/tasks/{tid}/interrupt', {'kind': 'STOP'}),
        ('post', f'/api/v1/tasks/{tid}/confirmations/create-event', {'approved': True, 'plan_version': 1}),
    ]:
        r = getattr(client, method)(path, headers=auth(bob), **({'json': body} if body else {}))
        assert r.status_code == 404, (path, r.status_code)       # not 403: do not reveal it exists
    # Bob's STOP attempt must not have changed Alice's task
    assert client.get(f'/api/v1/tasks/{tid}', headers=auth(alice)).json()['status'] != 'CANCELLED'


def test_body_user_id_is_ignored(client):
    alice, bob = token(client, 'alice'), token(client, 'bob')
    tid = create(client, auth(alice), user_id='bob')          # client tries to claim another user
    assert client.get(f'/api/v1/tasks/{tid}', headers=auth(bob)).status_code == 404
    assert client.get(f'/api/v1/tasks/{tid}', headers=auth(alice)).status_code == 200


def test_anonymous_user_cannot_see_authenticated_users_tasks(client):
    tid = create(client, auth(token(client, 'alice')))
    assert client.get(f'/api/v1/tasks/{tid}').status_code == 404
    anon_tid = create(client)                                 # optional mode: no token still works
    assert client.get(f'/api/v1/tasks/{anon_tid}').status_code == 200


def test_stale_approval_still_rejected_for_owner(client):
    alice = token(client, 'alice')
    tid = create(client, auth(alice))
    path = f'/api/v1/tasks/{tid}/confirmations/read-deadline'
    assert client.post(path, json={'approved': True, 'plan_version': 2}, headers=auth(alice)).status_code == 409
    r = client.post(path, json={'approved': True, 'plan_version': 1}, headers=auth(alice))
    assert r.status_code == 200 and r.json()['journal'][-1]['user_id'] == 'alice'   # bound to the token's user


# ---- modes and bad tokens -------------------------------------------------------------------
def test_invalid_token_rejected_even_in_optional_mode(client):
    r = client.post('/api/v1/tasks', json={'instruction': 'x'}, headers=auth('v1.bad.token'))
    assert r.status_code == 401
    r = client.post('/api/v1/tasks', json={'instruction': 'x'}, headers={'Authorization': 'Basic abc'})
    assert r.status_code == 401


def test_required_mode_needs_token(client):
    app.state.auth_settings = AuthSettings(mode='required', dev_tokens_enabled=True)
    assert client.post('/api/v1/tasks', json={'instruction': 'x'}).status_code == 401
    alice = token(client, 'alice')
    assert client.post('/api/v1/tasks', json={'instruction': 'x'}, headers=auth(alice)).status_code == 201


def test_tokens_never_logged(client, caplog):
    alice = token(client, 'alice')
    with caplog.at_level(logging.DEBUG):
        create(client, auth(alice))
        client.get('/api/v1/tasks/x', headers=auth('v1.bad.token'))
    text = '\n'.join(r.getMessage() for r in caplog.records)
    assert alice not in text and 'v1.bad.token' not in text
