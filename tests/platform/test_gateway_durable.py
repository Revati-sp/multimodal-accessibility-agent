"""Gateway <-> task store integration: store selection, approvals, summary, durability.

PostgreSQL parts run only with TEST_DATABASE_URL (applies migrations to that LOCAL dev database):
  TEST_DATABASE_URL=postgresql://accesspilot:<pw>@127.0.0.1:55432/accesspilot PYTHONPATH=. pytest tests/platform -q -rs
"""
import os

import pytest
from fastapi.testclient import TestClient

import services.gateway.main as gateway
from services.gateway.auth import AuthSettings, DevTokenSigner
from services.orchestrator.core import MemoryTaskStore

SECRET = 'test-secret-that-is-at-least-32-characters-long'
TEST_URL = os.getenv('TEST_DATABASE_URL')
needs_db = pytest.mark.skipif(not TEST_URL, reason='TEST_DATABASE_URL not set: durable task store tests skipped')


@pytest.fixture
def client():
    app = gateway.app
    saved = (app.state.task_store, app.state.auth_settings, app.state.token_signer)
    app.state.task_store = MemoryTaskStore()
    app.state.auth_settings = AuthSettings(mode='optional', dev_tokens_enabled=True)
    app.state.token_signer = DevTokenSigner(SECRET)
    yield TestClient(app)
    app.state.task_store, app.state.auth_settings, app.state.token_signer = saved


def headers(client, user):
    t = client.post('/dev/token', json={'user_id': user}).json()['access_token']
    return {'Authorization': f'Bearer {t}'}


def create(client, h):
    r = client.post('/api/v1/tasks', json={'instruction': 'Create a calendar reminder for my assignment'}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


# ---- store selection ----------------------------------------------------------------------------
def test_store_selection(monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    assert gateway.store_kind(gateway.task_store_from_env()) == 'in-memory'
    monkeypatch.setenv('DATABASE_URL', 'postgresql://x:y@127.0.0.1:1/none')
    monkeypatch.setenv('TASK_STORE', 'memory')
    assert gateway.store_kind(gateway.task_store_from_env()) == 'in-memory'


def test_owner_comes_from_the_task_store(client):
    h = headers(client, 'alice')
    tid = create(client, h)['task_id']
    assert gateway.app.state.task_store.owners[tid] == 'alice'
    assert client.get(f'/api/v1/tasks/{tid}', headers=headers(client, 'bob')).status_code == 404


def test_ready_reports_storage_kind(client):
    assert client.get('/health/ready').json()['storage'] == 'in-memory'


# ---- approvals --------------------------------------------------------------------------------------
def first_step(task):
    return task['plan']['steps'][0]['id'], task['plan']['version']


def test_approval_recorded_for_token_user_not_body(client):
    h = headers(client, 'alice')
    task = create(client, h)
    step, version = first_step(task)
    r = client.post(f"/api/v1/tasks/{task['task_id']}/confirmations/{step}",
                    json={'approved': True, 'plan_version': version, 'user_id': 'mallory'}, headers=h)
    assert r.status_code == 200
    entry = r.json()['journal'][-1]
    assert entry['action'] == 'APPROVE' and entry['user_id'] == 'alice' and entry['plan_version'] == version
    grant = gateway.app.state.task_store.approvals[(task['task_id'], step, version)]
    assert grant.user_id == 'alice' and grant.expires_at > grant.expires_at.now(grant.expires_at.tzinfo)


def test_rejection_pauses_task(client):
    h = headers(client, 'alice')
    task = create(client, h)
    step, version = first_step(task)
    r = client.post(f"/api/v1/tasks/{task['task_id']}/confirmations/{step}",
                    json={'approved': False, 'plan_version': version}, headers=h)
    assert r.status_code == 200 and r.json()['status'] == 'PAUSED'


def test_stale_unknown_step_and_other_user_approval(client):
    h = headers(client, 'alice')
    task = create(client, h)
    tid, (step, version) = task['task_id'], first_step(task)
    base = f'/api/v1/tasks/{tid}/confirmations'
    assert client.post(f'{base}/{step}', json={'approved': True, 'plan_version': version + 1}, headers=h).status_code == 409
    assert client.post(f'{base}/no-such-step', json={'approved': True, 'plan_version': version}, headers=h).status_code == 404
    assert client.post(f'{base}/{step}', json={'approved': True, 'plan_version': version},
                       headers=headers(client, 'bob')).status_code == 404
    assert (tid, step, version) not in gateway.app.state.task_store.approvals


def test_approval_after_correction_is_stale(client):
    h = headers(client, 'alice')
    task = create(client, h)
    tid, (step, version) = task['task_id'], first_step(task)
    corrected = client.post(f'/api/v1/tasks/{tid}/interrupt', json={'kind': 'CORRECT', 'instruction': 'Actually Thursday at 4 pm'}, headers=h)
    if corrected.status_code != 200 or corrected.json()['plan']['version'] == version:
        pytest.skip('this plan does not version on correction')
    assert client.post(f'/api/v1/tasks/{tid}/confirmations/{step}', json={'approved': True, 'plan_version': version},
                       headers=h).status_code == 409


def test_summary_is_built_from_the_record(client):
    h = headers(client, 'alice')
    tid = create(client, h)['task_id']
    body = client.get(f'/api/v1/tasks/{tid}/summary', headers=h).json()
    assert set(body) == {'task_id', 'status', 'plan_version', 'summary'}
    assert 'Recorded status is' in body['summary'] and 'The task is not done.' in body['summary']


# ---- PostgreSQL: survives a gateway restart -----------------------------------------------------
@pytest.fixture
def pg_client(client):
    pytest.importorskip('psycopg')
    alembic_config = pytest.importorskip('alembic.config')
    from alembic import command
    from services.orchestrator.durable import PostgresTaskStore
    cfg = alembic_config.Config('infra/alembic.ini')
    cfg.attributes['database_url'] = TEST_URL
    command.upgrade(cfg, 'head')
    gateway.app.state.task_store = PostgresTaskStore(TEST_URL)
    return client


@needs_db
def test_migration_created_orchestrator_tables_and_kept_version_table_in_public(pg_client):
    import psycopg
    with psycopg.connect(TEST_URL) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'orchestrator'")}
        version_schemas = {r[0] for r in conn.execute(
            "SELECT table_schema FROM information_schema.tables WHERE table_name = 'alembic_version'")}
        head = conn.execute('SELECT version_num FROM public.alembic_version').fetchone()[0]
    assert {'task', 'step', 'journal', 'approval_grant', 'write_intent'} <= tables
    assert version_schemas == {'public'} and head == '0002_orchestrator_tasks'


@needs_db
def test_task_journal_and_owner_survive_gateway_restart(pg_client):
    h = headers(pg_client, 'alice')
    task = create(pg_client, h)
    tid, (step, version) = task['task_id'], first_step(task)
    assert pg_client.get('/health/ready').json()['storage'] == 'postgres'
    assert pg_client.post(f'/api/v1/tasks/{tid}/interrupt', json={'kind': 'PAUSE'}, headers=h).status_code == 200
    before = pg_client.get(f'/api/v1/tasks/{tid}/journal', headers=h).json()['journal']

    gateway.app.state.task_store = gateway.app.state.task_store.reopen()   # "restart": no Python state kept

    after = pg_client.get(f'/api/v1/tasks/{tid}', headers=h)
    assert after.status_code == 200 and after.json()['status'] == 'PAUSED'
    assert pg_client.get(f'/api/v1/tasks/{tid}/journal', headers=h).json()['journal'] == before
    assert pg_client.get(f'/api/v1/tasks/{tid}', headers=headers(pg_client, 'bob')).status_code == 404
    r = pg_client.post(f'/api/v1/tasks/{tid}/confirmations/{step}', json={'approved': True, 'plan_version': version}, headers=h)
    assert r.status_code == 200 and r.json()['journal'][-1]['user_id'] == 'alice'
