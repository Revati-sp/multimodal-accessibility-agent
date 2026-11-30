"""Gateway-side platform wiring: database pool, Redis client, event publisher (owner: Yukta).

Nothing is connected unless configured, so mock mode and the unit tests need no services:
  DATABASE_URL  -> Database pool (services/gateway/db.py), opened without blocking startup
  REDIS_URL     -> Redis client + RedisStreamSink (services/gateway/events.py)
  EVENT_OUTBOX  -> 'postgres' to use the durable outbox (needs DATABASE_URL), default 'memory'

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
        return platform

    # ---- health -------------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        components: dict[str, Any] = {
            'database': self.db.health() if self.db is not None else {'status': 'not_configured'},
            'redis': self._redis_health(),
        }
        if self.model_router is not None:
            components['model'] = self.model_router.health()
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
