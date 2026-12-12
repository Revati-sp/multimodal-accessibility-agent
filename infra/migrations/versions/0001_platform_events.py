"""Platform schema: event dedupe ledger and event outbox (Gateway and Platform Layer).

Revision ID: 0001_platform_events
Revises:
Create Date: 2026-11-29
"""
from alembic import op

revision = '0001_platform_events'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('CREATE SCHEMA IF NOT EXISTS platform')
    # One row per (consumer group, event) that was fully processed. Inserted in the SAME
    # transaction as the consumer's state change, so a duplicate delivery is a no-op.
    op.execute("""
        CREATE TABLE platform.processed_event (
            consumer_group TEXT NOT NULL,
            event_id       TEXT NOT NULL,
            task_id        TEXT NOT NULL,
            kind           TEXT NOT NULL,
            processed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (consumer_group, event_id)
        )""")
    # Events that must reach Redis. Survives a Redis outage or gateway restart.
    op.execute("""
        CREATE TABLE platform.event_outbox (
            seq             BIGSERIAL PRIMARY KEY,
            event_id        TEXT NOT NULL UNIQUE,
            task_id         TEXT NOT NULL,
            body            JSONB NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            published_at    TIMESTAMPTZ,
            attempts        INTEGER NOT NULL DEFAULT 0,
            last_error_code TEXT
        )""")
    op.execute('CREATE INDEX event_outbox_unpublished ON platform.event_outbox (seq) WHERE published_at IS NULL')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS platform.event_outbox')
    op.execute('DROP TABLE IF EXISTS platform.processed_event')
    op.execute('DROP SCHEMA IF EXISTS platform')
