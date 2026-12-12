"""Orchestrator task tables: snapshot of services/orchestrator/schema.sql (definitions from the Planning and Orchestration Layer).

Revision ID: 0002_orchestrator_tasks
Revises: 0001_platform_events
Create Date: 2026-11-29

The DDL below is a COPY of schema.sql at sha256 c6cd375cf56323ee, applied unchanged in the
``orchestrator`` schema (the schema PostgresTaskStore uses). Applied migrations are never edited:
a later change to these tables needs a NEW migration (defined by the Planning and Orchestration Layer, run by the Gateway and Platform Layer).
PostgresTaskStore also runs CREATE TABLE IF NOT EXISTS on startup; on a migrated database that is a no-op.
"""
from alembic import op

revision = '0002_orchestrator_tasks'
down_revision = '0001_platform_events'
branch_labels = None
depends_on = None

SCHEMA_SQL_SHA256 = 'c6cd375cf56323ee113fa83f4a4706b6133817130deab5dc4fb79a6213d45f3f'

DDL = '-- Orchestrator task tables. Ramya owns these definitions.\n-- Yukta owns database infrastructure and migration execution.\n-- Apply this DDL in the orchestrator schema.\n\nCREATE TABLE IF NOT EXISTS task (\n    task_id TEXT PRIMARY KEY,\n    user_id TEXT NOT NULL,\n    instruction TEXT NOT NULL,\n    status TEXT NOT NULL,\n    current_plan_version INTEGER NOT NULL,\n    awaiting_step_id TEXT\n);\n\nCREATE TABLE IF NOT EXISTS plan_version (\n    task_id TEXT NOT NULL REFERENCES task (task_id),\n    version INTEGER NOT NULL,\n    goal TEXT NOT NULL,\n    PRIMARY KEY (task_id, version)\n);\n\nCREATE TABLE IF NOT EXISTS step (\n    task_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    step_id TEXT NOT NULL,\n    position INTEGER NOT NULL,\n    action TEXT NOT NULL,\n    application TEXT NOT NULL,\n    arguments JSONB NOT NULL,\n    risk_tier TEXT NOT NULL,\n    status TEXT NOT NULL,\n    PRIMARY KEY (task_id, plan_version, step_id),\n    FOREIGN KEY (task_id, plan_version) REFERENCES plan_version (task_id, version)\n);\n\nCREATE TABLE IF NOT EXISTS step_dependency (\n    task_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    step_id TEXT NOT NULL,\n    depends_on TEXT NOT NULL,\n    position INTEGER NOT NULL,\n    PRIMARY KEY (task_id, plan_version, step_id, depends_on),\n    FOREIGN KEY (task_id, plan_version, step_id)\n        REFERENCES step (task_id, plan_version, step_id)\n);\n\nCREATE TABLE IF NOT EXISTS journal (\n    task_id TEXT NOT NULL REFERENCES task (task_id),\n    position INTEGER NOT NULL,\n    entry JSONB NOT NULL,\n    PRIMARY KEY (task_id, position)\n);\n\nCREATE TABLE IF NOT EXISTS approval (\n    task_id TEXT NOT NULL REFERENCES task (task_id),\n    step_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    user_id TEXT NOT NULL,\n    action TEXT NOT NULL,\n    arguments TEXT NOT NULL,\n    expires_at TIMESTAMPTZ NOT NULL,\n    approved BOOLEAN NOT NULL,\n    PRIMARY KEY (task_id, step_id, plan_version)\n);\n\nCREATE TABLE IF NOT EXISTS approval_request (\n    task_id TEXT NOT NULL REFERENCES task (task_id),\n    step_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    PRIMARY KEY (task_id, step_id, plan_version)\n);\n\nCREATE TABLE IF NOT EXISTS step_attempt (\n    task_id TEXT NOT NULL REFERENCES task (task_id),\n    step_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    attempts INTEGER NOT NULL,\n    PRIMARY KEY (task_id, step_id, plan_version)\n);\n\n-- Write-intent rows. One idempotency key is one logical write.\n-- The first INTENDED to DISPATCHED claim is compare-and-set.\n\nCREATE TABLE IF NOT EXISTS write_intent (\n    idempotency_key TEXT PRIMARY KEY,\n    task_id TEXT NOT NULL,\n    step_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    action TEXT NOT NULL,\n    application TEXT NOT NULL,\n    arguments JSONB NOT NULL,\n    arguments_digest TEXT NOT NULL,\n    status TEXT NOT NULL,\n    external_id TEXT,\n    created_at TIMESTAMPTZ NOT NULL\n);\n\nCREATE TABLE IF NOT EXISTS write_intent_history (\n    idempotency_key TEXT NOT NULL REFERENCES write_intent (idempotency_key),\n    position INTEGER NOT NULL,\n    status TEXT NOT NULL,\n    route TEXT,\n    at TIMESTAMPTZ NOT NULL,\n    evidence JSONB NOT NULL,\n    PRIMARY KEY (idempotency_key, position)\n);\n\n-- Approval grants for ApprovalChecker. used_by_key is the one logical write\n-- allowed to consume the grant. A different key cannot claim it.\n\nCREATE TABLE IF NOT EXISTS approval_grant (\n    approval_id TEXT PRIMARY KEY,\n    user_id TEXT NOT NULL,\n    task_id TEXT NOT NULL,\n    step_id TEXT NOT NULL,\n    plan_version INTEGER NOT NULL,\n    action TEXT NOT NULL,\n    arguments_digest TEXT NOT NULL,\n    expires_at TIMESTAMPTZ NOT NULL,\n    used_by_key TEXT\n);\n\nCREATE INDEX IF NOT EXISTS approval_grant_step\n    ON approval_grant (task_id, step_id, plan_version);\n'


def _statements(script: str) -> list[str]:
    lines = [line.split('--', 1)[0] for line in script.splitlines()]
    return [part.strip() for part in '\n'.join(lines).split(';') if part.strip()]


def upgrade() -> None:
    op.execute('CREATE SCHEMA IF NOT EXISTS orchestrator')
    op.execute('SET LOCAL search_path TO orchestrator')
    for statement in _statements(DDL):
        op.execute(statement)
    op.execute('SET LOCAL search_path TO "$user", public')   # alembic_version stays in public


def downgrade() -> None:
    op.execute('DROP SCHEMA IF EXISTS orchestrator CASCADE')
