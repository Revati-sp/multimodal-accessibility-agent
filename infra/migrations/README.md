# Database migrations (Alembic)

Owner of tooling and execution: **Yukta**. Owner of task-domain table definitions: **Ramya**.

| Revision | Tables | Owner of meaning |
|---|---|---|
| `0001_platform_events` | `platform.processed_event`, `platform.event_outbox` | Yukta |
| next (pending) | Ramya's task tables from `services/orchestrator/schema.sql` | Ramya |

Ramya's tables are **not** migrated yet. One open item: `task` needs an owner `user_id` (for
WebSocket scoping). Her `approval_grant` table (approval_id, arguments_digest, used_by_key) already
matches `ApprovalChecker`. When `user_id` lands, Yukta adds a migration that applies her DDL
unchanged; Ramya reviews it. Compose runs all migrations via the `migrate` service.

## Commands (repo root)

```bash
export DATABASE_URL=postgresql+psycopg://accesspilot:<local password>@127.0.0.1:55432/accesspilot
alembic -c infra/alembic.ini upgrade head      # apply
alembic -c infra/alembic.ini current           # show applied revision
alembic -c infra/alembic.ini downgrade -1      # undo the last revision (dev only)
```

Rules: migrations are plain SQL via `op.execute`; never edit an applied revision, add a new one;
no data or credentials in migration files.
