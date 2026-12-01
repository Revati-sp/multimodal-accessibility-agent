"""Per-idempotency-key mutual exclusion for ``ExecutionService``.

One logical write must be handled by one caller at a time, for the WHOLE step (claim, send,
read-back, journal updates). A journal compare-and-set on INTENDED -> DISPATCHED alone is not
enough: once the first caller has moved past DISPATCHED, a second caller holding an older
snapshot could send again (found by tests/execution/test_postgres_journal.py).

  InProcessKeyLocks           one process (default; striped re-entrant locks, bounded memory)
  PostgresAdvisoryKeyLock     several processes sharing one database (session advisory lock,
                              released automatically if the process dies)
"""
from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from typing import Callable, ContextManager, Iterator

KeyLock = Callable[[str], ContextManager[None]]


class InProcessKeyLocks:
    def __init__(self, stripes: int = 64) -> None:
        if stripes < 1:
            raise ValueError('stripes must be >= 1')
        self._locks = [threading.RLock() for _ in range(stripes)]

    def __call__(self, key: str) -> ContextManager[None]:
        return self._locks[_hash64(key) % len(self._locks)]


class PostgresAdvisoryKeyLock:
    """Cross-process lock per key via ``pg_advisory_lock``. Touches no tables.

    Waits at most ``wait_s`` for another holder; on timeout it raises, which the service reports
    as ESCALATED (nothing is sent).
    """

    def __init__(self, dsn: str, *, wait_s: float = 30.0, local: InProcessKeyLocks | None = None) -> None:
        if not dsn or not dsn.strip():
            raise ValueError('database url is required')
        if wait_s <= 0:
            raise ValueError('wait_s must be > 0')
        prefix = 'postgresql+psycopg://'
        dsn = dsn.strip()
        self._dsn = 'postgresql://' + dsn[len(prefix):] if dsn.startswith(prefix) else dsn
        self._wait_ms = int(wait_s * 1000)
        self._local = local or InProcessKeyLocks()

    @contextmanager
    def __call__(self, key: str) -> Iterator[None]:
        import psycopg
        lock_id = _signed64(key)
        with self._local(key):  # same-process callers queue here without extra connections
            with psycopg.connect(self._dsn, autocommit=True) as conn:
                conn.execute(f'SET lock_timeout = {self._wait_ms}')
                conn.execute('SELECT pg_advisory_lock(%s)', (lock_id,))
                try:
                    yield
                finally:
                    conn.execute('SELECT pg_advisory_unlock(%s)', (lock_id,))


def _hash64(key: str) -> int:
    return int.from_bytes(hashlib.sha256(('accesspilot-write:' + key).encode()).digest()[:8], 'big')


def _signed64(key: str) -> int:
    value = _hash64(key)
    return value - (1 << 64) if value >= (1 << 63) else value
