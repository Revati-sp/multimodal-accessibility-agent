"""PostgreSQL write-intent journal.

Implements the WriteIntentJournal interface. record_intent commits INTENDED
before it returns. The first move from INTENDED to DISPATCHED is a row lock
plus compare-and-set, so a second caller cannot claim that same send.
This is not a live calendar.
"""

from __future__ import annotations

from pathlib import Path
import re

import psycopg
from psycopg import sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.execution.approvals import arguments_digest
from services.execution.write_journal import (
    TERMINAL_STATUSES,
    IdempotencyConflict,
    IntentStatus,
    WriteIntent,
)
from shared.schemas import ExecutionRequest

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_DDL = Path(__file__).with_name("schema.sql").read_text()


class PostgresWriteJournal:
    """Durable write intents. Each method commits before it returns."""

    def __init__(self, dsn: str, *, schema: str = "orchestrator"):
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("database url is required")
        if not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError("invalid schema name")
        self.schema = schema
        self._dsn = _normalize_dsn(dsn.strip())
        self._ensure_schema()

    def record_intent(self, request: ExecutionRequest) -> WriteIntent:
        digest = arguments_digest(request.step.arguments)
        try:
            return self._insert_intent(request, digest)
        except UniqueViolation:
            return self._existing_or_conflict(request, digest)

    def get(self, idempotency_key: str) -> WriteIntent | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT idempotency_key FROM write_intent WHERE idempotency_key = %s",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            return _load(conn, idempotency_key)

    def transition(
        self,
        idempotency_key: str,
        status: IntentStatus,
        *,
        route: str | None = None,
        external_id: str | None = None,
        evidence: dict | None = None,
    ) -> WriteIntent:
        with self._connect() as conn:
            with conn.transaction():
                row = _lock(conn, idempotency_key)
                if row is None:
                    raise KeyError(idempotency_key)
                current = IntentStatus(row["status"])
                _allow(idempotency_key, current, status)
                stored_external = external_id if external_id else row["external_id"]
                if status == IntentStatus.DISPATCHED and current == IntentStatus.INTENDED:
                    updated = conn.execute(
                        """
                        UPDATE write_intent
                        SET status = %s, external_id = %s
                        WHERE idempotency_key = %s AND status = %s
                        """,
                        (status.value, stored_external, idempotency_key, IntentStatus.INTENDED.value),
                    )
                    if updated.rowcount != 1:
                        raise ValueError(f"dispatch already claimed for {idempotency_key!r}")
                else:
                    conn.execute(
                        """
                        UPDATE write_intent
                        SET status = %s, external_id = %s
                        WHERE idempotency_key = %s
                        """,
                        (status.value, stored_external, idempotency_key),
                    )
                _append_history(conn, idempotency_key, status, route, evidence)
                return _load(conn, idempotency_key)

    def drop_schema(self) -> None:
        if not self.schema.startswith("orch_"):
            raise RuntimeError("refusing to drop the task schema")
        with psycopg.connect(self._dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def _insert_intent(self, request: ExecutionRequest, digest: str) -> WriteIntent:
        step = request.step
        with self._connect() as conn:
            with conn.transaction():
                row = _lock(conn, request.idempotency_key)
                if row is not None:
                    _same_write(row, request, digest)
                    return _load(conn, request.idempotency_key)
                conn.execute(
                    """
                    INSERT INTO write_intent (
                        idempotency_key, task_id, step_id, plan_version, action, application,
                        arguments, arguments_digest, status, external_id, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, now())
                    """,
                    (
                        request.idempotency_key,
                        request.task_id,
                        step.id,
                        step.plan_version,
                        step.action,
                        step.application,
                        Jsonb(dict(step.arguments)),
                        digest,
                        IntentStatus.INTENDED.value,
                    ),
                )
                _append_history(conn, request.idempotency_key, IntentStatus.INTENDED, None, None)
                return _load(conn, request.idempotency_key)

    def _existing_or_conflict(self, request: ExecutionRequest, digest: str) -> WriteIntent:
        with self._connect() as conn:
            with conn.transaction():
                row = _lock(conn, request.idempotency_key)
                if row is None:
                    raise UniqueViolation("write intent insert lost the race and the row is missing")
                _same_write(row, request, digest)
                return _load(conn, request.idempotency_key)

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


def _allow(key: str, current: IntentStatus, status: IntentStatus) -> None:
    undo = current == IntentStatus.VERIFIED and status == IntentStatus.COMPENSATED
    if current in TERMINAL_STATUSES and status != current and not undo:
        raise ValueError(f"intent {key!r} is terminal ({current.value})")
    if status == IntentStatus.DISPATCHED and current == IntentStatus.DISPATCHED:
        raise ValueError(f"dispatch already claimed for {key!r}")


def _same_write(row: dict, request: ExecutionRequest, digest: str) -> None:
    same = (row["task_id"], row["step_id"], row["action"], row["arguments_digest"]) == (
        request.task_id,
        request.step.id,
        request.step.action,
        digest,
    )
    if not same:
        raise IdempotencyConflict(
            f"idempotency key {request.idempotency_key!r} already journaled for a different write"
        )


def _lock(conn, idempotency_key: str):
    return conn.execute(
        "SELECT * FROM write_intent WHERE idempotency_key = %s FOR UPDATE",
        (idempotency_key,),
    ).fetchone()


def _append_history(conn, idempotency_key: str, status: IntentStatus, route: str | None, evidence: dict | None) -> None:
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS position FROM write_intent_history WHERE idempotency_key = %s",
        (idempotency_key,),
    ).fetchone()["position"]
    conn.execute(
        """
        INSERT INTO write_intent_history (idempotency_key, position, status, route, at, evidence)
        VALUES (%s, %s, %s, %s, now(), %s)
        """,
        (idempotency_key, position, status.value, route, Jsonb(dict(evidence or {}))),
    )


def _load(conn, idempotency_key: str) -> WriteIntent:
    row = conn.execute(
        "SELECT * FROM write_intent WHERE idempotency_key = %s",
        (idempotency_key,),
    ).fetchone()
    history_rows = conn.execute(
        """
        SELECT status, route, at, evidence
        FROM write_intent_history
        WHERE idempotency_key = %s
        ORDER BY position
        """,
        (idempotency_key,),
    ).fetchall()
    history = [
        {
            "status": item["status"],
            "route": item["route"],
            "at": item["at"].isoformat(),
            "evidence": dict(item["evidence"] or {}),
        }
        for item in history_rows
    ]
    return WriteIntent(
        idempotency_key=row["idempotency_key"],
        task_id=row["task_id"],
        step_id=row["step_id"],
        plan_version=row["plan_version"],
        action=row["action"],
        application=row["application"],
        arguments=dict(row["arguments"]),
        arguments_digest=row["arguments_digest"],
        status=IntentStatus(row["status"]),
        external_id=row["external_id"],
        history=history,
        created_at=row["created_at"],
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
