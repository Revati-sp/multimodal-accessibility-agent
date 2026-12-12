"""Gateway-side platform wiring: database pool, Redis client, event publisher (Gateway and Platform Layer).

Nothing is connected unless configured, so mock mode and the unit tests need no services:
  DATABASE_URL  -> Database pool (services/gateway/db.py), opened without blocking startup
  REDIS_URL     -> Redis client + RedisStreamSink (services/gateway/events.py)
  EVENT_OUTBOX  -> 'postgres' to use the durable outbox (needs DATABASE_URL), default 'memory'
  ACCESSPILOT_TESTBED_URL -> the ExecutionService, built ONCE here via build_service_from_env(sink=
                   event_sink), with the orchestrator's durable journal + approval ledger when DATABASE_URL is set.
                   Building it executes nothing by itself.
  AUTO_DISPATCH  -> '1' lets the gateway call the orchestrator's store.dispatch() after create, a valid
                   approval, RESUME and CORRECT (services/gateway/dispatch.py). Default '0'. Has no effect
                   without an ExecutionService. MOCK testbed only; no live calendar is wired here.

The gateway does NOT publish task events itself; the orchestrator and execution service do,
through ``platform.event_sink``. The gateway only re-sends queued events (``flush_loop``).
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class Platform:
    db: Any = None                  # services.gateway.db.Database
    redis: Any = None               # redis.Redis
    event_sink: Any = None          # services.gateway.events.RedisStreamSink
    model_router: Any = None        # services.model_router.router.ModelRouter (None = not built)
    execution_service: Any = None   # services.execution.service.ExecutionService (None = not configured)
    testbed_url: str | None = None
    auto_dispatch: bool = False     # AUTO_DISPATCH=1; dispatch also needs execution_service
    _flush_task: asyncio.Task | None = field(default=None, repr=False)

    # ---- construction -----------------------------------------------------------------
    @classmethod
    def disabled(cls) -> 'Platform':
        return cls()

    @classmethod
    def from_env(cls) -> 'Platform':
        platform = cls()
        from services.model_router.router import build_router_from_env
        platform.model_router = build_router_from_env()   # MODEL_MODE=mock -> offline mock only
        from .db import Database, DatabaseSettings
        settings = DatabaseSettings.from_env()
        if settings is not None:
            platform.db = Database(settings)
            platform.db.open(wait=False)          # start even if Postgres is down; /ready reports it
        if os.getenv('REDIS_URL'):
            from .events import InMemoryOutbox, PostgresOutbox, RedisStreamSink, redis_from_env
            platform.redis = redis_from_env()
            use_pg = os.getenv('EVENT_OUTBOX', 'memory') == 'postgres'
            if use_pg and platform.db is None:
                raise RuntimeError('EVENT_OUTBOX=postgres needs DATABASE_URL')
            outbox = PostgresOutbox(platform.db) if use_pg else InMemoryOutbox()
            platform.event_sink = RedisStreamSink(platform.redis, outbox)
        testbed_url = os.getenv('ACCESSPILOT_TESTBED_URL', '').strip()
        if testbed_url:
            from services.execution.factory import build_service_from_env
            # Fail loudly at startup if misconfigured (e.g. no DATABASE_URL for the durable journal).
            platform.execution_service = build_service_from_env(sink=platform.event_sink)
            platform.testbed_url = testbed_url
        flag = os.getenv('AUTO_DISPATCH', '0').strip()
        if flag not in ('0', '1'):
            raise RuntimeError("AUTO_DISPATCH must be '0' or '1'")
        platform.auto_dispatch = flag == '1'
        if platform.auto_dispatch and platform.execution_service is None:
            log.warning('AUTO_DISPATCH=1 but no execution service (ACCESSPILOT_TESTBED_URL unset): nothing is dispatched')
        return platform

    # ---- health -------------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        components: dict[str, Any] = {
            'database': self.db.health() if self.db is not None else {'status': 'not_configured'},
            'redis': self._redis_health(),
        }
        if self.model_router is not None:
            components['model'] = self.model_router.health()
        if self.execution_service is not None:
            components['execution'] = self._execution_health()
        if self.event_sink is not None:
            components['event_outbox'] = {'status': 'ok', 'queued': self._queued()}
        return components

    def _redis_health(self) -> dict[str, Any]:
        if self.redis is None:
            return {'status': 'not_configured'}
        try:
            self.redis.ping()
            return {'status': 'ok'}
        except Exception as exc:
            return {'status': 'unavailable', 'error': type(exc).__name__}

    def _execution_health(self) -> dict[str, Any]:
        """TCP reachability of the testbed only. No HTTP request: the testbed counts requests for
        its seeded fault scenarios, and a health probe must not change an experiment."""
        import socket
        from urllib.parse import urlsplit
        parts = urlsplit(self.testbed_url or '')
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        sink = 'redis' if self.event_sink is not None else 'none'
        try:
            with socket.create_connection((parts.hostname or '', port), timeout=1.0):
                pass
        except OSError as exc:
            return {'status': 'unavailable', 'testbed': 'unreachable', 'event_sink': sink, 'error': type(exc).__name__,
                    'auto_dispatch': self.auto_dispatch}
        return {'status': 'ok', 'testbed': 'reachable', 'event_sink': sink,
                'routers': sorted(self.execution_service.routers), 'auto_dispatch': self.auto_dispatch}

    def _queued(self) -> int | None:
        try:
            return len(self.event_sink.outbox)
        except Exception:
            return None

    # ---- outbox flushing ----------------------------------------------------------------
    def flush_once(self) -> int:
        if self.event_sink is None:
            return 0
        try:
            return self.event_sink.flush()
        except Exception as exc:   # outbox store down: try again next tick
            log.warning('outbox flush failed error=%s', type(exc).__name__)
            return 0

    async def flush_loop(self, interval_s: float = 2.0) -> None:
        while True:
            await asyncio.sleep(interval_s)
            await asyncio.to_thread(self.flush_once)

    def start(self) -> None:
        if self.event_sink is not None and self._flush_task is None:
            self._flush_task = asyncio.get_running_loop().create_task(self.flush_loop())

    async def stop(self) -> None:
        if self._flush_task is not None:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None
        self.flush_once()                    # last attempt to deliver queued events
        if self.redis is not None:
            try:
                self.redis.close()
            except Exception:
                pass
        if self.db is not None:
            self.db.close()


def is_ready(components: dict[str, Any]) -> bool:
    """Ready unless a CONFIGURED dependency is down. Not configured is fine (mock mode)."""
    return all(c.get('status') in ('ok', 'not_configured') for c in components.values())
