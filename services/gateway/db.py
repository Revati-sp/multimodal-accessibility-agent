"""PostgreSQL connection pool and health check (platform infrastructure, Gateway and Platform Layer).

Responsibility boundary:
  * Gateway and Platform Layer: the pool, settings, migration tooling/execution and the ``platform`` schema
    (event dedupe + event outbox tables, see infra/migrations/).
  * Planning and Orchestration Layer: task-domain tables and their meaning (task, plan, step, journal, approvals).
    Its code receives connections from this pool; it does not create its own.

Nothing here logs the database URL or password. Use ``redact_url`` for any diagnostics.
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger(__name__)


def to_psycopg_conninfo(url: str) -> str:
    """Accept SQLAlchemy-style URLs (``postgresql+psycopg://``) and return a libpq URL."""
    for prefix in ('postgresql+psycopg://', 'postgresql+psycopg2://', 'postgres://'):
        if url.startswith(prefix):
            return 'postgresql://' + url[len(prefix):]
    return url


def to_sqlalchemy_url(url: str) -> str:
    """Return a SQLAlchemy URL that uses the psycopg (v3) driver."""
    conninfo = to_psycopg_conninfo(url)
    if conninfo.startswith('postgresql://'):
        return 'postgresql+psycopg://' + conninfo[len('postgresql://'):]
    return conninfo


def redact_url(url: str) -> str:
    """Hide the password in a URL so it is safe to show in logs or health output."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return '<unparseable url>'
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f':{parts.password}@', ':***@')
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@dataclass(frozen=True)
class DatabaseSettings:
    url: str
    min_size: int = 1
    max_size: int = 10
    timeout_s: float = 5.0          # wait for a free connection
    connect_timeout_s: int = 5      # TCP/auth connect

    @classmethod
    def from_env(cls) -> 'DatabaseSettings | None':
        """Read DATABASE_URL etc. Returns None when no database is configured (mock mode)."""
        url = os.getenv('DATABASE_URL', '').strip()
        if not url:
            return None
        return cls(url=url,
                   min_size=int(os.getenv('DB_POOL_MIN', '1')),
                   max_size=int(os.getenv('DB_POOL_MAX', '10')),
                   timeout_s=float(os.getenv('DB_POOL_TIMEOUT', '5')),
                   connect_timeout_s=int(os.getenv('DB_CONNECT_TIMEOUT', '5')))


class Database:
    """Thin wrapper around a psycopg ``ConnectionPool``. Open once per process."""

    def __init__(self, settings: DatabaseSettings):
        from psycopg_pool import ConnectionPool  # imported lazily: mock mode needs no driver

        if settings.min_size < 0 or settings.max_size < max(1, settings.min_size):
            raise ValueError('invalid pool size')
        self.settings = settings
        self._pool = ConnectionPool(
            conninfo=to_psycopg_conninfo(settings.url),
            min_size=settings.min_size, max_size=settings.max_size, timeout=settings.timeout_s,
            kwargs={'connect_timeout': settings.connect_timeout_s, 'application_name': 'accesspilot'},
            open=False, name='accesspilot')

    def open(self, wait: bool = True) -> None:
        self._pool.open(wait=wait, timeout=self.settings.timeout_s)
        log.info('database pool opened (%s)', redact_url(self.settings.url))

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """Borrow a connection. The block commits on success and rolls back on error."""
        with self._pool.connection() as conn:
            yield conn

    def health(self) -> dict[str, Any]:
        """Never raises; returns a status dict without secrets."""
        try:
            with self.connection() as conn:
                conn.execute('SELECT 1')
            stats = self._pool.get_stats()
            return {'status': 'ok', 'pool_size': stats.get('pool_size'), 'pool_available': stats.get('pool_available')}
        except Exception as exc:  # report the class only; messages can contain host details
            return {'status': 'unavailable', 'error': type(exc).__name__}
