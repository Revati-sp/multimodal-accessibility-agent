"""PostgreSQL approval ledger for ApprovalChecker.

A grant is bound to one user, task, step, plan version, action, argument
digest, and expiry. consume lets one idempotency key use it. The same key
may retry. A different key cannot. This is not a live approval service.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from pathlib import Path
import json
import re

import psycopg
from psycopg import sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from services.execution.approvals import ApprovalGrant, arguments_digest

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_DDL = Path(__file__).with_name("schema.sql").read_text()


class PostgresApprovalLedger:
    """Durable grants. Each method commits before it returns."""

    def __init__(self, dsn: str, *, schema: str = "orchestrator"):
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("database url is required")
        if not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError("invalid schema name")
        self.schema = schema
        self._dsn = _normalize_dsn(dsn.strip())
        self._ensure_schema()

    def add(self, grant: ApprovalGrant) -> None:
        if grant.expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        try:
            with self._connect() as conn:
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO approval_grant (
                            approval_id, user_id, task_id, step_id, plan_version, action,
                            arguments_digest, expires_at, used_by_key
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL)
                        """,
                        (
                            grant.approval_id,
                            grant.user_id,
                            grant.task_id,
                            grant.step_id,
                            grant.plan_version,
                            grant.action,
                            grant.arguments_digest,
                            grant.expires_at,
                        ),
                    )
        except UniqueViolation as exc:
            raise ValueError(f"approval {grant.approval_id!r} is already recorded") from exc

    def grants_for(self, *, task_id: str, step_id: str, plan_version: int) -> list[ApprovalGrant]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT approval_id, user_id, task_id, step_id, plan_version, action,
                       arguments_digest, expires_at
                FROM approval_grant
                WHERE task_id = %s AND step_id = %s AND plan_version = %s
                ORDER BY approval_id
                """,
                (task_id, step_id, plan_version),
            ).fetchall()
        return [_grant(row) for row in rows]

    def consume(self, approval_id: str, idempotency_key: str) -> bool:
        """Claim the grant for this key. True for the first claim and the same key again."""
        if not isinstance(idempotency_key, str) or not idempotency_key:
            return False
        with self._connect() as conn:
            with conn.transaction():
                updated = conn.execute(
                    """
                    UPDATE approval_grant
                    SET used_by_key = %s
                    WHERE approval_id = %s
                      AND (used_by_key IS NULL OR used_by_key = %s)
                    """,
                    (idempotency_key, approval_id, idempotency_key),
                )
                return updated.rowcount == 1

    def drop_schema(self) -> None:
        if not self.schema.startswith("orch_"):
            raise RuntimeError("refusing to drop the task schema")
        with psycopg.connect(self._dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def _ensure_schema(self) -> None:
        with psycopg.connect(self._dsn) as conn:
            with conn.transaction():
                conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.schema)))
                _prepare(conn, self.schema)
                for statement in _statements(_DDL):
                    conn.execute(statement)

    def _connect(self):
        conn = psycopg.connect(self._dsn)
        _prepare(conn, self.schema)
        return conn


def record_grant(conn, approval) -> None:
    """Write or remove the service grant inside the caller's transaction.

    An approval inserts one grant. A rejection deletes that grant only when it
    has not been consumed. A consumed grant is left in place.
    """
    arguments = json.loads(approval.arguments)
    digest = arguments_digest(arguments)
    approval_id = _approval_id(approval, digest)
    if not approval.approved:
        conn.execute(
            """
            DELETE FROM approval_grant
            WHERE approval_id = %s AND used_by_key IS NULL
            """,
            (approval_id,),
        )
        return
    conn.execute(
        """
        INSERT INTO approval_grant (
            approval_id, user_id, task_id, step_id, plan_version, action,
            arguments_digest, expires_at, used_by_key
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL)
        ON CONFLICT (approval_id) DO NOTHING
        """,
        (
            approval_id,
            approval.user_id,
            approval.task_id,
            approval.step_id,
            approval.plan_version,
            approval.action,
            digest,
            approval.expires_at,
        ),
    )


def _approval_id(approval, digest: str) -> str:
    raw = f"{approval.task_id}|{approval.step_id}|{approval.plan_version}|{approval.user_id}|{digest}"
    return sha256(raw.encode()).hexdigest()


def _grant(row: dict) -> ApprovalGrant:
    expires_at = row["expires_at"]
    if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
        raise ValueError("stored expiry is not timezone-aware")
    return ApprovalGrant(
        approval_id=row["approval_id"],
        user_id=row["user_id"],
        task_id=row["task_id"],
        step_id=row["step_id"],
        plan_version=row["plan_version"],
        action=row["action"],
        arguments_digest=row["arguments_digest"],
        expires_at=expires_at,
    )


def _prepare(conn, schema: str) -> None:
    conn.row_factory = dict_row
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))


def _statements(script: str) -> list[str]:
    lines = []
    for line in script.splitlines():
        comment = line.find("--")
        if comment >= 0:
            line = line[:comment]
        lines.append(line)
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


def _normalize_dsn(dsn: str) -> str:
    prefix = "postgresql+psycopg://"
    if dsn.startswith(prefix):
        return "postgresql://" + dsn[len(prefix):]
    return dsn
