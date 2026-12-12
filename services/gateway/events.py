"""Redis Streams transport for frozen ``TaskEvent`` v1.0.0 (Gateway and Platform Layer).

Layout
  * ``ap:events``           global stream; consumer groups read it (orchestrator, projections).
  * ``ap:task:<task_id>``   per-task stream; the gateway's /ws/session reads it for one task and
                            can replay from a last-seen id after a reconnect.
  * ``ap:events:dead``      events that failed validation (unsupported schema version, bad JSON).
Both data streams are written in one MULTI/EXEC, so they never disagree. Each entry has the
fields ``event`` (the TaskEvent JSON) plus ``event_id``, ``task_id`` and ``kind`` for filtering.

Delivery semantics
  * Publish is at-least-once: a failed publish is queued and re-sent in order by ``flush()``.
    The same event can therefore arrive twice; consumers dedupe by ``event_id``.
  * ``EventConsumer`` processes each event at most once per consumer group (dedupe store) and
    acknowledges (XACK) only after the handler succeeded. A handler error leaves the event
    pending, so it is redelivered.
  * Per-task order: one stream preserves publish order. Run ONE consumer per group (or partition
    by task) if the handler relies on order; otherwise use the plan_version check.

Nothing here logs payloads; only event_id, task_id, kind and error class names.
``RedisStreamSink`` satisfies ``EventSink`` in services/execution/events.py by shape.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from shared.schemas import SCHEMA_VERSION, TaskEvent

log = logging.getLogger(__name__)

GLOBAL_STREAM = 'ap:events'
DEAD_LETTER_STREAM = 'ap:events:dead'
TASK_STREAM_PREFIX = 'ap:task:'
MAX_EVENT_BYTES = 64 * 1024
TASK_STREAM_MAXLEN = 1000        # approximate trim per task stream
GLOBAL_STREAM_MAXLEN = 100_000   # approximate trim of the global stream


def task_stream(task_id: str) -> str:
    return f'{TASK_STREAM_PREFIX}{task_id}'


def redis_from_env(url: str | None = None, *, socket_timeout_s: float = 0.5) -> Any:
    """Redis client with SHORT timeouts: the execution service publishes while holding a
    per-key lock, so a slow Redis must fail fast rather than stall execution."""
    import redis  # lazy: mock mode needs no Redis client

    url = url or os.getenv('REDIS_URL', '')
    if not url:
        raise RuntimeError('REDIS_URL is not set')
    return redis.Redis.from_url(url, decode_responses=True, socket_timeout=socket_timeout_s,
                                socket_connect_timeout=socket_timeout_s, health_check_interval=30)


class EventTooLarge(ValueError):
    """Event JSON exceeds MAX_EVENT_BYTES; not queued (re-sending would fail the same way)."""


class PublishDeferred(RuntimeError):
    """Redis was unavailable; the event is queued and will be re-sent by ``flush()``.

    Raised so callers (ExecutionService counts sink exceptions as publish_failures) can see that
    delivery is delayed. The external effect is unaffected either way.
    """


# --------------------------------------------------------------------------------------------
# Outbox: where undelivered events wait.
class Outbox(Protocol):
    def add(self, event: TaskEvent) -> None: ...
    def pending(self, limit: int) -> list[TaskEvent]: ...
    def mark_published(self, event_id: str) -> None: ...
    def mark_failed(self, event_id: str, error_code: str) -> None: ...
    def __len__(self) -> int: ...


class InMemoryOutbox:
    """DEV/TEST: bounded, in order, lost on restart. Use PostgresOutbox for durability."""

    def __init__(self, max_items: int = 10_000) -> None:
        self._items: deque[TaskEvent] = deque()
        self._ids: set[str] = set()
        self.max_items = max_items
        self.dropped = 0

    def add(self, event: TaskEvent) -> None:
        if event.event_id in self._ids:
            return
        if len(self._items) >= self.max_items:  # never block execution; count and log the loss
            old = self._items.popleft()
            self._ids.discard(old.event_id)
            self.dropped += 1
            log.error('event outbox full; dropped oldest event_id=%s task_id=%s', old.event_id, old.task_id)
        self._items.append(event)
        self._ids.add(event.event_id)

    def pending(self, limit: int) -> list[TaskEvent]:
        return list(self._items)[:limit]

    def mark_published(self, event_id: str) -> None:
        if event_id in self._ids:
            self._items = deque(e for e in self._items if e.event_id != event_id)
            self._ids.discard(event_id)

    def mark_failed(self, event_id: str, error_code: str) -> None:
        pass

    def __len__(self) -> int:
        return len(self._items)


class PostgresOutbox:
    """Durable outbox in ``platform.event_outbox`` (migration 0001). ``db`` is a gateway Database."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def add(self, event: TaskEvent) -> None:
        with self.db.connection() as conn:
            conn.execute(
                'INSERT INTO platform.event_outbox (event_id, task_id, body) VALUES (%s, %s, %s::jsonb) '
                'ON CONFLICT (event_id) DO NOTHING',
                (event.event_id, event.task_id, event.model_dump_json()))

    def pending(self, limit: int) -> list[TaskEvent]:
        with self.db.connection() as conn:
            rows = conn.execute(
                'SELECT body::text FROM platform.event_outbox WHERE published_at IS NULL ORDER BY seq LIMIT %s',
                (limit,)).fetchall()
        return [TaskEvent.model_validate_json(r[0]) for r in rows]

    def mark_published(self, event_id: str) -> None:
        with self.db.connection() as conn:
            conn.execute('UPDATE platform.event_outbox SET published_at = now() WHERE event_id = %s', (event_id,))

    def mark_failed(self, event_id: str, error_code: str) -> None:
        with self.db.connection() as conn:
            conn.execute('UPDATE platform.event_outbox SET attempts = attempts + 1, last_error_code = %s '
                         'WHERE event_id = %s', (error_code, event_id))

    def __len__(self) -> int:
        with self.db.connection() as conn:
            return conn.execute('SELECT count(*) FROM platform.event_outbox WHERE published_at IS NULL').fetchone()[0]


# --------------------------------------------------------------------------------------------
def encode(event: TaskEvent) -> dict[str, str]:
    body = event.model_dump_json()
    if len(body.encode()) > MAX_EVENT_BYTES:
        raise EventTooLarge(f'event {event.event_id} is larger than {MAX_EVENT_BYTES} bytes')
    return {'event': body, 'event_id': event.event_id, 'task_id': event.task_id, 'kind': event.kind}


class RedisStreamSink:
    """``EventSink`` on Redis Streams with an outbox for events Redis did not accept.

    Order guarantee: queued events are always sent before a newer one, so a task's events reach
    the stream in publish order even across a Redis outage.
    """

    def __init__(self, client: Any, outbox: Outbox | None = None, *,
                 global_stream: str = GLOBAL_STREAM) -> None:
        self.client = client
        self.outbox: Outbox = outbox if outbox is not None else InMemoryOutbox()
        self.global_stream = global_stream
        self._lock = threading.Lock()

    def publish(self, event: TaskEvent) -> None:
        fields = encode(event)  # EventTooLarge propagates; it is a bug, not an outage
        with self._lock:
            if len(self.outbox) and not self._flush_locked():
                self.outbox.add(event)  # keep order behind the backlog
                raise PublishDeferred(f'redis unavailable; {len(self.outbox)} event(s) queued')
            try:
                self._xadd(fields)
            except Exception as exc:
                self.outbox.add(event)
                log.warning('publish deferred event_id=%s task_id=%s error=%s',
                            event.event_id, event.task_id, type(exc).__name__)
                raise PublishDeferred('redis unavailable; event queued') from exc

    def flush(self, limit: int = 500) -> int:
        """Re-send queued events in order. Returns how many were sent. Never raises."""
        with self._lock:
            before = len(self.outbox)
            self._flush_locked(limit)
            return before - len(self.outbox)

    def _flush_locked(self, limit: int = 500) -> bool:
        """True when the backlog is empty afterwards."""
        for event in self.outbox.pending(limit):
            try:
                self._xadd(encode(event))
            except EventTooLarge:
                self.outbox.mark_published(event.event_id)  # cannot ever succeed; drop with a log
                log.error('dropped oversized queued event_id=%s', event.event_id)
                continue
            except Exception as exc:
                self.outbox.mark_failed(event.event_id, type(exc).__name__)
                return False
            self.outbox.mark_published(event.event_id)
        return len(self.outbox) == 0

    def _xadd(self, fields: dict[str, str]) -> None:
        pipe = self.client.pipeline(transaction=True)
        pipe.xadd(self.global_stream, fields, maxlen=GLOBAL_STREAM_MAXLEN, approximate=True)
        pipe.xadd(task_stream(fields['task_id']), fields, maxlen=TASK_STREAM_MAXLEN, approximate=True)
        pipe.execute()


# --------------------------------------------------------------------------------------------
# Consumer side.
Handler = Callable[[TaskEvent, Any], None]   # (event, db connection or None) -> None


class DedupeStore(Protocol):
    def run_once(self, group: str, event: TaskEvent, handler: Handler) -> bool:
        """Run ``handler`` unless (group, event_id) was already processed.

        Returns True if it ran now, False if it was a duplicate. If the handler raises, nothing is
        recorded and the exception propagates (the event will be redelivered).
        """
        ...


class InMemoryDedupeStore:
    """DEV/TEST: not shared between processes and lost on restart."""

    def __init__(self) -> None:
        self._done: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def run_once(self, group: str, event: TaskEvent, handler: Handler) -> bool:
        key = (group, event.event_id)
        with self._lock:
            if key in self._done:
                return False
            handler(event, None)
            self._done.add(key)
            return True


class PostgresDedupeStore:
    """Marks the event processed and runs the handler in ONE transaction: either both happen or
    neither. The handler receives the connection so its state change joins that transaction."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def run_once(self, group: str, event: TaskEvent, handler: Handler) -> bool:
        with self.db.connection() as conn:
            with conn.transaction():
                row = conn.execute(
                    'INSERT INTO platform.processed_event (consumer_group, event_id, task_id, kind) '
                    'VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1',
                    (group, event.event_id, event.task_id, event.kind)).fetchone()
                if row is None:
                    return False
                handler(event, conn)
                return True


@dataclass
class ConsumeReport:
    processed: list[str] = field(default_factory=list)   # event ids handled now
    duplicates: list[str] = field(default_factory=list)  # already handled; acked, not re-run
    failed: list[str] = field(default_factory=list)      # handler raised; left pending
    rejected: list[str] = field(default_factory=list)    # invalid; moved to dead letter, acked


def decode(fields: dict[str, str] | None) -> TaskEvent:
    """Validate a stream entry. Raises ValueError with a short code on failure."""
    if not fields or 'event' not in fields:
        raise ValueError('missing_event_field')
    try:
        event = TaskEvent.model_validate_json(fields['event'])
    except ValidationError as exc:
        locs = {str(err['loc'][0]) for err in exc.errors() if err.get('loc')}
        raise ValueError('unsupported_schema_version' if 'schema_version' in locs else 'invalid_event') from exc
    return event


class EventConsumer:
    def __init__(self, client: Any, *, group: str, consumer: str, handler: Handler,
                 dedupe: DedupeStore, stream: str = GLOBAL_STREAM,
                 dead_letter_stream: str = DEAD_LETTER_STREAM) -> None:
        self.client, self.group, self.consumer = client, group, consumer
        self.handler, self.dedupe = handler, dedupe
        self.stream, self.dead_letter_stream = stream, dead_letter_stream
        self._recovered = False

    def ensure_group(self) -> None:
        try:
            self.client.xgroup_create(self.stream, self.group, id='0', mkstream=True)
        except Exception as exc:
            if 'BUSYGROUP' not in str(exc):
                raise

    def poll_once(self, count: int = 50, block_ms: int | None = None) -> ConsumeReport:
        """Process one batch. On the first call, re-process this consumer's own unacked events
        (left over from a crash) before reading new ones."""
        report = ConsumeReport()
        if not self._recovered:
            self._process(self._read('0', count, None), report)
            self._recovered = True
        self._process(self._read('>', count, block_ms), report)
        return report

    def retry_pending(self, count: int = 50) -> ConsumeReport:
        """Re-process this consumer's own unacked events (e.g. after a handler error)."""
        report = ConsumeReport()
        self._process(self._read('0', count, None), report)
        return report

    def claim_stale(self, min_idle_ms: int = 60_000, count: int = 50) -> ConsumeReport:
        """Take over events another (crashed) consumer left unacked for ``min_idle_ms``."""
        result = self.client.xautoclaim(self.stream, self.group, self.consumer, min_idle_ms,
                                        start_id='0-0', count=count)
        report = ConsumeReport()
        self._process(result[1], report)
        return report

    # ---- internals ----------------------------------------------------------------------
    def _read(self, start: str, count: int, block_ms: int | None) -> list[tuple[str, Any]]:
        reply = self.client.xreadgroup(self.group, self.consumer, {self.stream: start},
                                       count=count, block=block_ms)
        if not reply:
            return []
        if isinstance(reply, dict):          # RESP3
            entries = next(iter(reply.values()))
            return entries[0] if entries and isinstance(entries[0], list) else entries
        return reply[0][1]                   # RESP2: [[stream, [(id, fields), ...]]]

    def _process(self, entries: list[tuple[str, Any]], report: ConsumeReport) -> None:
        for entry_id, fields in entries:
            if not fields:                   # trimmed/deleted while pending
                self.client.xack(self.stream, self.group, entry_id)
                continue
            try:
                event = decode(fields)
            except ValueError as exc:
                self.client.xadd(self.dead_letter_stream, {
                    'source_id': entry_id, 'group': self.group, 'reason': str(exc),
                    'event_id': str(fields.get('event_id', '')), 'raw': str(fields.get('event', ''))[:MAX_EVENT_BYTES]})
                self.client.xack(self.stream, self.group, entry_id)
                report.rejected.append(entry_id)
                log.warning('rejected event entry=%s reason=%s', entry_id, exc)
                continue
            try:
                ran = self.dedupe.run_once(self.group, event, self.handler)
            except Exception as exc:
                report.failed.append(event.event_id)  # not acked: redelivered later
                log.warning('handler failed event_id=%s kind=%s error=%s', event.event_id, event.kind,
                            type(exc).__name__)
                continue
            self.client.xack(self.stream, self.group, entry_id)
            (report.processed if ran else report.duplicates).append(event.event_id)


__all__ = ['GLOBAL_STREAM', 'DEAD_LETTER_STREAM', 'SCHEMA_VERSION', 'task_stream', 'redis_from_env',
           'RedisStreamSink', 'InMemoryOutbox', 'PostgresOutbox', 'PublishDeferred', 'EventTooLarge',
           'EventConsumer', 'InMemoryDedupeStore', 'PostgresDedupeStore', 'ConsumeReport', 'decode', 'encode']
