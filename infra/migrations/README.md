# Database migrations (Alembic)

Owner of tooling and execution: **Yukta**. Owner of task-domain table definitions: **Ramya**.

| Revision | Tables | Owner of meaning |
|---|---|---|
| `0001_platform_events` | `platform.processed_event`, `platform.event_outbox` | Yukta |
| next (pending) | Ramya's task tables from `services/orchestrator/schema.sql` | Ramya |

Ramya's tables are **not** migrated yet. Before they are, two open review items need agreement:
`task` needs an owner `user_id` (for WebSocket scoping), and the `approval` table must match
`ApprovalChecker` in `services/execution/approvals.py` (approval_id, arguments_digest, single use).
When agreed, Yukta adds a migration that applies Ramya's DDL unchanged; Ramya reviews it.

## Commands (repo root)

```bash
export DATABASE_URL=postgresql+psycopg://accesspilot:<local password>@127.0.0.1:55432/accesspilot
alembic -c infra/alembic.ini upgrade head      # apply
alembic -c infra/alembic.ini current           # show applied revision
alembic -c infra/alembic.ini downgrade -1      # undo the last revision (dev only)
```

Rules: migrations are plain SQL via `op.execute`; never edit an applied revision, add a new one;
no data or credentials in migration files.
