# Database migrations (Alembic)

Migration tooling and execution: **Gateway and Platform Layer**. Task-domain table definitions: **Planning and Orchestration Layer**.

| Revision | Tables | Defined by |
|---|---|---|
| `0001_platform_events` | `platform.processed_event`, `platform.event_outbox` | Gateway and Platform Layer |
| next (pending) | task tables from `services/orchestrator/schema.sql` | Planning and Orchestration Layer |

The task tables are **not** migrated yet. One open item: `task` needs an owner `user_id` (for
WebSocket scoping). Its `approval_grant` table (approval_id, arguments_digest, used_by_key) already
matches `ApprovalChecker`. When `user_id` lands, the Gateway and Platform Layer adds a migration that applies that DDL
unchanged, and the Planning and Orchestration Layer reviews it. Compose runs all migrations via the `migrate` service.

## Commands (repo root)

```bash
export DATABASE_URL=postgresql+psycopg://accesspilot:<local password>@127.0.0.1:55432/accesspilot
alembic -c infra/alembic.ini upgrade head      # apply
alembic -c infra/alembic.ini current           # show applied revision
alembic -c infra/alembic.ini downgrade -1      # undo the last revision (dev only)
```

Rules: migrations are plain SQL via `op.execute`; never edit an applied revision, add a new one;
no data or credentials in migration files.
