"""PostgreSQL task store.

Status, plan, steps, dependencies, approvals, and the journal commit in one
transaction. A nested pause during dispatch shares that transaction, so the
in-flight step and the pause are saved together. This is not a live calendar.
"""

from __future__ import annotations

from pathlib import Path
import re

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.orchestrator.approvals import record_grant
from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.dispatch import BoundApproval
from shared.schemas import Plan, RiskTier, StepStatus, TaskStatus, TaskStep, TaskView

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_DDL = Path(__file__).with_name("schema.sql").read_text()


class PostgresTaskStore:
    """Same task operations as the memory store, backed by the orchestrator schema."""

    def __init__(self, dsn: str, *, schema: str = "orchestrator"):
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("database url is required")
        if not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError("invalid schema name")
        self.schema = schema
        self._dsn = _normalize_dsn(dsn.strip())
        self._depth = 0
        self._conn = None
        self._mem: MemoryTaskStore | None = None
        self._dirty: set[str] = set()
        self._ensure_schema()

    def create(self, instruction, *, user_id, clock=None, timezone=None, model=None, calendar_application=None):
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("invalid transition")
        return self._run(
            None,
            lambda mem: mem.create(instruction, user_id=user_id, clock=clock, timezone=timezone, model=model,
                                   calendar_application=calendar_application),
            insert=True,
        )

    def owner(self, task_id: str) -> str | None:
        if self._depth:
            if task_id not in self._mem.records:
                self._load(self._conn, self._mem, task_id, lock=False)
            return self._mem.owners.get(task_id)
        with psycopg.connect(self._dsn) as conn:
            _prepare(conn, self.schema)
            mem = MemoryTaskStore()
            if not self._load(conn, mem, task_id, lock=False):
                return None
            return mem.owners.get(task_id)

    def get(self, task_id):
        if self._depth:
            if task_id not in self._mem.records:
                self._load(self._conn, self._mem, task_id, lock=False)
            return self._mem.get(task_id)
        with psycopg.connect(self._dsn) as conn:
            _prepare(conn, self.schema)
            mem = MemoryTaskStore()
            self._load(conn, mem, task_id, lock=False)
            return mem.get(task_id)

    def interrupt(self, task_id, kind, instruction=None, *, clock=None, timezone=None, reconcile=None):
        return self._run(
            task_id,
            lambda mem: mem.interrupt(
                task_id,
                kind,
                instruction,
                clock=clock,
                timezone=timezone,
                reconcile=reconcile,
            ),
        )

    def dispatch(self, task_id, *, executor=None, service=None, user_id, verifier=None, plan_version=None, now=None, allow_reversible_writes=False):
        return self._run(
            task_id,
            lambda mem: mem.dispatch(
                task_id,
                executor=executor,
                service=service,
                user_id=user_id,
                verifier=verifier,
                plan_version=plan_version,
                now=now,
                allow_reversible_writes=allow_reversible_writes,
            ),
        )

    def decide(self, task_id, step_id, *, approved, user_id, plan_version, expires_at, now=None):
        return self._run(
            task_id,
            lambda mem: mem.decide(
                task_id,
                step_id,
                approved=approved,
                user_id=user_id,
                plan_version=plan_version,
                expires_at=expires_at,
                now=now,
            ),
        )

    def apply_text(self, text, *, user_id, active_task_id=None, now=None, expires_at=None, clock=None, timezone=None):
        return self._run(
            active_task_id,
            lambda mem: mem.apply_text(
                text,
                user_id=user_id,
                active_task_id=active_task_id,
                now=now,
                expires_at=expires_at,
                clock=clock,
                timezone=timezone,
            ),
        )

    def plan_versions(self, task_id: str) -> list[int]:
        if self._depth:
            return _versions(self._conn, task_id)
        with psycopg.connect(self._dsn) as conn:
            _prepare(conn, self.schema)
            return _versions(conn, task_id)

    def reopen(self) -> PostgresTaskStore:
        """A new instance. Python state is empty; committed rows remain."""
        return PostgresTaskStore(self._dsn, schema=self.schema)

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

    def _run(self, task_id, fn, *, insert=False):
        # A pause inside dispatch must see the unsaved running step and commit with it.
        if self._depth:
            return self._invoke(task_id, fn, insert=insert)
        with psycopg.connect(self._dsn) as conn:
            _prepare(conn, self.schema)
            with conn.transaction():
                self._conn = conn
                self._mem = MemoryTaskStore()
                self._dirty = set()
                self._depth = 1
                try:
                    result = self._invoke(task_id, fn, insert=insert)
                    for saved_id in self._dirty:
                        if saved_id in self._mem.records:
                            _save(conn, self._mem, saved_id)
                    return result
                finally:
                    self._depth = 0
                    self._conn = None
                    self._mem = None
                    self._dirty = set()

    def _invoke(self, task_id, fn, *, insert: bool):
        if not insert and task_id not in self._mem.records:
            self._load(self._conn, self._mem, task_id, lock=True)
        result = fn(self._mem)
        saved_id = getattr(result, "task_id", None) or task_id
        if saved_id:
            self._dirty.add(saved_id)
        return result

    def _load(self, conn, mem: MemoryTaskStore, task_id: str, *, lock: bool) -> bool:
        if task_id in mem.records:
            return True
        query = """
            SELECT user_id, instruction, status, current_plan_version, awaiting_step_id
            FROM task
            WHERE task_id = %s
        """
        if lock:
            query += " FOR UPDATE"
        task = conn.execute(query, (task_id,)).fetchone()
        if task is None:
            return False
        version = task["current_plan_version"]
        plan_row = conn.execute(
            "SELECT goal FROM plan_version WHERE task_id = %s AND version = %s",
            (task_id, version),
        ).fetchone()
        if plan_row is None:
            raise RuntimeError("task plan version is missing")
        steps = _load_steps(conn, task_id, version)
        journal = [
            row["entry"]
            for row in conn.execute(
                "SELECT entry FROM journal WHERE task_id = %s ORDER BY position",
                (task_id,),
            ).fetchall()
        ]
        mem.records[task_id] = TaskView(
            task_id=task_id,
            instruction=task["instruction"],
            status=TaskStatus(task["status"]),
            plan=Plan(task_id=task_id, goal=plan_row["goal"], version=version, steps=steps),
            journal=journal,
        )
        mem.owners[task_id] = task["user_id"]
        if task["awaiting_step_id"]:
            mem.awaiting[task_id] = task["awaiting_step_id"]
        for row in conn.execute(
            """
            SELECT step_id, plan_version, user_id, action, arguments, expires_at, approved
            FROM approval
            WHERE task_id = %s
            """,
            (task_id,),
        ).fetchall():
            mem.approvals[(task_id, row["step_id"], row["plan_version"])] = BoundApproval(
                user_id=row["user_id"],
                task_id=task_id,
                step_id=row["step_id"],
                plan_version=row["plan_version"],
                action=row["action"],
                arguments=row["arguments"],
                expires_at=row["expires_at"],
                approved=row["approved"],
            )
        mem.approval_requests.update(
            (task_id, row["step_id"], row["plan_version"])
            for row in conn.execute(
                "SELECT step_id, plan_version FROM approval_request WHERE task_id = %s",
                (task_id,),
            ).fetchall()
        )
        for row in conn.execute(
            "SELECT step_id, plan_version, attempts FROM step_attempt WHERE task_id = %s",
            (task_id,),
        ).fetchall():
            mem.attempts[(task_id, row["step_id"], row["plan_version"])] = row["attempts"]
        return True


def _prepare(conn, schema: str) -> None:
    conn.row_factory = dict_row
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))


def _versions(conn, task_id: str) -> list[int]:
    rows = conn.execute(
        "SELECT version FROM plan_version WHERE task_id = %s ORDER BY version",
        (task_id,),
    ).fetchall()
    return [row["version"] for row in rows]


def _load_steps(conn, task_id: str, version: int) -> list[TaskStep]:
    dependencies: dict[str, list[tuple[int, str]]] = {}
    for row in conn.execute(
        """
        SELECT step_id, depends_on, position
        FROM step_dependency
        WHERE task_id = %s AND plan_version = %s
        ORDER BY position
        """,
        (task_id, version),
    ).fetchall():
        dependencies.setdefault(row["step_id"], []).append((row["position"], row["depends_on"]))
    steps = []
    for row in conn.execute(
        """
        SELECT step_id, plan_version, action, application, arguments, risk_tier, status
        FROM step
        WHERE task_id = %s AND plan_version = %s
        ORDER BY position
        """,
        (task_id, version),
    ).fetchall():
        depends = [item[1] for item in sorted(dependencies.get(row["step_id"], []))]
        steps.append(
            TaskStep(
                id=row["step_id"],
                plan_version=row["plan_version"],
                action=row["action"],
                application=row["application"],
                arguments=row["arguments"],
                depends_on=depends,
                risk_tier=RiskTier(row["risk_tier"]),
                status=StepStatus(row["status"]),
            )
        )
    return steps


def _save(conn, mem: MemoryTaskStore, task_id: str) -> None:
    view = mem.records[task_id]
    version = view.plan.version
    conn.execute(
        """
        INSERT INTO task (
            task_id, user_id, instruction, status, current_plan_version, awaiting_step_id
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (task_id) DO UPDATE SET
            instruction = EXCLUDED.instruction,
            status = EXCLUDED.status,
            current_plan_version = EXCLUDED.current_plan_version,
            awaiting_step_id = EXCLUDED.awaiting_step_id
        """,
        (
            view.task_id,
            mem.owners[task_id],
            view.instruction,
            view.status.value,
            version,
            mem.awaiting.get(task_id),
        ),
    )
    conn.execute(
        """
        INSERT INTO plan_version (task_id, version, goal)
        VALUES (%s, %s, %s)
        ON CONFLICT (task_id, version) DO UPDATE SET goal = EXCLUDED.goal
        """,
        (view.task_id, version, view.plan.goal),
    )
    conn.execute(
        "DELETE FROM step_dependency WHERE task_id = %s AND plan_version = %s",
        (view.task_id, version),
    )
    conn.execute(
        "DELETE FROM step WHERE task_id = %s AND plan_version = %s",
        (view.task_id, version),
    )
    for position, step in enumerate(view.plan.steps):
        conn.execute(
            """
            INSERT INTO step (
                task_id, plan_version, step_id, position, action, application,
                arguments, risk_tier, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                view.task_id,
                step.plan_version,
                step.id,
                position,
                step.action,
                step.application,
                Jsonb(dict(step.arguments)),
                step.risk_tier.value,
                step.status.value,
            ),
        )
        for dep_position, dep in enumerate(step.depends_on):
            conn.execute(
                """
                INSERT INTO step_dependency (task_id, plan_version, step_id, depends_on, position)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (view.task_id, step.plan_version, step.id, dep, dep_position),
            )
    conn.execute("DELETE FROM journal WHERE task_id = %s", (view.task_id,))
    for position, entry in enumerate(view.journal):
        conn.execute(
            "INSERT INTO journal (task_id, position, entry) VALUES (%s, %s, %s)",
            (view.task_id, position, Jsonb(dict(entry))),
        )
    _replace_children(conn, mem, view.task_id)


def _replace_children(conn, mem: MemoryTaskStore, task_id: str) -> None:
    conn.execute("DELETE FROM approval WHERE task_id = %s", (task_id,))
    for approval in mem.approvals.values():
        if approval.task_id != task_id:
            continue
        conn.execute(
            """
            INSERT INTO approval (
                task_id, step_id, plan_version, user_id, action, arguments, expires_at, approved
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                approval.task_id,
                approval.step_id,
                approval.plan_version,
                approval.user_id,
                approval.action,
                approval.arguments,
                approval.expires_at,
                approval.approved,
            ),
        )
        record_grant(conn, approval)
    conn.execute("DELETE FROM approval_request WHERE task_id = %s", (task_id,))
    for saved_task, step_id, plan_version in mem.approval_requests:
        if saved_task != task_id:
            continue
        conn.execute(
            """
            INSERT INTO approval_request (task_id, step_id, plan_version)
            VALUES (%s, %s, %s)
            """,
            (task_id, step_id, plan_version),
        )
    conn.execute("DELETE FROM step_attempt WHERE task_id = %s", (task_id,))
    for (saved_task, step_id, plan_version), attempts in mem.attempts.items():
        if saved_task != task_id:
            continue
        conn.execute(
            """
            INSERT INTO step_attempt (task_id, step_id, plan_version, attempts)
            VALUES (%s, %s, %s, %s)
            """,
            (task_id, step_id, plan_version, attempts),
        )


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
