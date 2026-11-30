"""Database helper tests. The PostgreSQL part runs only when TEST_DATABASE_URL is set, e.g.
   docker compose -f infra/compose.yaml up -d postgres
   TEST_DATABASE_URL=postgresql://accesspilot:<pw>@127.0.0.1:55432/accesspilot PYTHONPATH=. pytest tests/platform
It applies the migrations to that database, so use a local dev/test database only."""
import os

import pytest

from shared.schemas import TaskEvent
from services.gateway.db import redact_url, to_psycopg_conninfo, to_sqlalchemy_url


def test_url_helpers():
    url = 'postgresql+psycopg://ap:secret@db:5432/ap'
    assert to_psycopg_conninfo(url) == 'postgresql://ap:secret@db:5432/ap'
    assert to_sqlalchemy_url('postgresql://ap:secret@db/ap') == 'postgresql+psycopg://ap:secret@db/ap'
    assert 'secret' not in redact_url(url) and '***' in redact_url(url)
    assert redact_url('postgresql://db/ap') == 'postgresql://db/ap'


TEST_URL = os.getenv('TEST_DATABASE_URL')
needs_db = pytest.mark.skipif(not TEST_URL, reason='TEST_DATABASE_URL not set: PostgreSQL integration tests skipped')


@pytest.fixture(scope='module')
def db():
    pytest.importorskip('psycopg_pool', reason='psycopg-pool not installed')
    alembic_config = pytest.importorskip('alembic.config', reason='alembic not installed')
    from alembic import command
    from services.gateway.db import Database, DatabaseSettings

    cfg = alembic_config.Config('infra/alembic.ini')
    cfg.attributes['database_url'] = TEST_URL
    command.upgrade(cfg, 'head')
    database = Database(DatabaseSettings(url=TEST_URL, max_size=2))
    database.open()
    with database.connection() as conn:
        conn.execute('TRUNCATE platform.processed_event, platform.event_outbox')
    yield database
    database.close()


def ev():
    return TaskEvent(task_id='task-db', plan_version=1, kind='step.verified', payload={'final': True})


@needs_db
def test_health(db):
    assert db.health()['status'] == 'ok'


@needs_db
def test_dedupe_runs_once_and_rolls_back_on_error(db):
    from services.gateway.events import PostgresDedupeStore
    store, e, calls = PostgresDedupeStore(db), ev(), []

    def boom(event, conn):
        raise RuntimeError('fail')
    with pytest.raises(RuntimeError):
        store.run_once('g', e, boom)               # failure must NOT mark it processed
    assert store.run_once('g', e, lambda event, conn: calls.append(1)) is True
    assert store.run_once('g', e, lambda event, conn: calls.append(1)) is False
    assert calls == [1]


@needs_db
def test_outbox_survives_and_orders(db):
    from services.gateway.events import PostgresOutbox
    box = PostgresOutbox(db)
    a, b = ev(), ev()
    box.add(a)
    box.add(b)
    box.add(a)                                      # idempotent
    assert [x.event_id for x in box.pending(10)] == [a.event_id, b.event_id]
    box.mark_published(a.event_id)
    assert [x.event_id for x in PostgresOutbox(db).pending(10)] == [b.event_id]
    assert len(box) == 1
