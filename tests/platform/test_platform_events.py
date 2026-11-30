"""Redis Streams publisher/consumer tests. Run without a Redis server via fakeredis."""
import json

import pytest

fakeredis = pytest.importorskip('fakeredis', reason='fakeredis not installed: pip install -r requirements-platform.txt')
import redis  # noqa: E402  (installed with fakeredis)

from shared.schemas import TaskEvent  # noqa: E402
from services.gateway.events import (  # noqa: E402
    DEAD_LETTER_STREAM, GLOBAL_STREAM, EventConsumer, EventTooLarge, InMemoryDedupeStore,
    PublishDeferred, RedisStreamSink, decode, task_stream)


def ev(task='task-1', kind='step.executed', **payload):
    return TaskEvent(task_id=task, plan_version=1, kind=kind, payload=payload)


class FlakyRedis:
    """Wraps a fake client; while ``down`` is True every pipeline execute fails like a timeout."""

    def __init__(self, inner):
        self.inner, self.down = inner, False

    def pipeline(self, transaction=True):
        pipe = self.inner.pipeline(transaction=transaction)
        if not self.down:
            return pipe
        outer = self

        class Broken:
            def __getattr__(self, name):
                attr = getattr(pipe, name)
                if name == 'execute':
                    def fail(*a, **k):
                        raise redis.exceptions.TimeoutError('simulated')
                    return fail if outer.down else attr
                return attr
        return Broken()

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.fixture
def r():
    return fakeredis.FakeRedis(decode_responses=True)


def ids_in(client, stream):
    return [fields['event_id'] for _, fields in client.xrange(stream)]


def consumer(client, handler, dedupe=None, name='c1', group='orchestrator'):
    c = EventConsumer(client, group=group, consumer=name, handler=handler,
                      dedupe=dedupe or InMemoryDedupeStore())
    c.ensure_group()
    return c


# ---- publish --------------------------------------------------------------------------------
def test_publish_writes_global_and_task_stream(r):
    e = ev()
    RedisStreamSink(r).publish(e)
    assert ids_in(r, GLOBAL_STREAM) == [e.event_id]
    assert ids_in(r, task_stream('task-1')) == [e.event_id]
    (_, fields), = r.xrange(GLOBAL_STREAM)
    assert decode(fields) == e
    assert fields['kind'] == 'step.executed' and fields['task_id'] == 'task-1'


def test_outage_queues_and_flush_preserves_order(r):
    flaky = FlakyRedis(r)
    sink = RedisStreamSink(flaky)
    events = [ev(attempt=i) for i in range(3)]
    flaky.down = True
    for e in events[:2]:
        with pytest.raises(PublishDeferred):
            sink.publish(e)
    assert len(sink.outbox) == 2 and ids_in(r, GLOBAL_STREAM) == []
    flaky.down = False
    sink.publish(events[2])          # backlog goes out first, then the new event
    assert ids_in(r, GLOBAL_STREAM) == [e.event_id for e in events]
    assert ids_in(r, task_stream('task-1')) == [e.event_id for e in events]
    assert len(sink.outbox) == 0


def test_flush_after_recovery(r):
    flaky = FlakyRedis(r)
    sink = RedisStreamSink(flaky)
    flaky.down = True
    e = ev()
    with pytest.raises(PublishDeferred):
        sink.publish(e)
    assert sink.flush() == 0          # still down: nothing sent, nothing lost
    flaky.down = False
    assert sink.flush() == 1
    assert ids_in(r, GLOBAL_STREAM) == [e.event_id]


def test_oversized_event_rejected_not_queued(r):
    sink = RedisStreamSink(r)
    with pytest.raises(EventTooLarge):
        sink.publish(ev(blob='x' * (70 * 1024)))
    assert len(sink.outbox) == 0


def test_republishing_same_event_is_harmless_for_consumers(r):
    """Disha's service may re-publish outcome.events; consumers must not repeat the action."""
    sink, e = RedisStreamSink(r), ev()
    sink.publish(e)
    sink.publish(e)
    seen = []
    report = consumer(r, lambda event, conn: seen.append(event.event_id)).poll_once()
    assert seen == [e.event_id]
    assert report.processed == [e.event_id] and report.duplicates == [e.event_id]
    assert r.xpending(GLOBAL_STREAM, 'orchestrator')['pending'] == 0


# ---- consume --------------------------------------------------------------------------------
def test_consumer_preserves_per_task_order(r):
    sink = RedisStreamSink(r)
    events = [ev(attempt=i) for i in range(5)]
    for e in events:
        sink.publish(e)
    seen = []
    consumer(r, lambda event, conn: seen.append(event.event_id)).poll_once()
    assert seen == [e.event_id for e in events]


def test_ack_only_after_success_and_redelivery_after_restart(r):
    e = ev()
    RedisStreamSink(r).publish(e)
    dedupe = InMemoryDedupeStore()

    def boom(event, conn):
        raise RuntimeError('db down')
    report = consumer(r, boom, dedupe).poll_once()
    assert report.failed == [e.event_id]
    assert r.xpending(GLOBAL_STREAM, 'orchestrator')['pending'] == 1   # NOT acked

    seen = []   # "restart": new consumer object, same name, picks up its unacked event
    report = consumer(r, lambda event, conn: seen.append(event.event_id), dedupe).poll_once()
    assert seen == [e.event_id] and report.processed == [e.event_id]
    assert r.xpending(GLOBAL_STREAM, 'orchestrator')['pending'] == 0


def test_retry_pending_after_handler_error(r):
    e = ev()
    RedisStreamSink(r).publish(e)
    calls = []

    def flaky_handler(event, conn):
        calls.append(event.event_id)
        if len(calls) == 1:
            raise RuntimeError('transient')
    c = consumer(r, flaky_handler)
    assert c.poll_once().failed == [e.event_id]
    assert c.retry_pending().processed == [e.event_id]
    assert calls == [e.event_id, e.event_id]


def test_unsupported_schema_version_goes_to_dead_letter(r):
    body = json.loads(ev().model_dump_json())
    body['schema_version'] = '2.0.0'
    r.xadd(GLOBAL_STREAM, {'event': json.dumps(body), 'event_id': body['event_id'], 'task_id': 'task-1', 'kind': body['kind']})
    seen = []
    report = consumer(r, lambda event, conn: seen.append(event)).poll_once()
    assert seen == [] and len(report.rejected) == 1
    (_, dead), = r.xrange(DEAD_LETTER_STREAM)
    assert dead['reason'] == 'unsupported_schema_version'
    assert r.xpending(GLOBAL_STREAM, 'orchestrator')['pending'] == 0


def test_invalid_event_goes_to_dead_letter(r):
    r.xadd(GLOBAL_STREAM, {'event': '{not json', 'event_id': 'x', 'task_id': 't', 'kind': 'task.created'})
    report = consumer(r, lambda event, conn: None).poll_once()
    assert len(report.rejected) == 1
    (_, dead), = r.xrange(DEAD_LETTER_STREAM)
    assert dead['reason'] == 'invalid_event'


def test_groups_are_independent(r):
    e = ev()
    RedisStreamSink(r).publish(e)
    a, b = [], []
    consumer(r, lambda event, conn: a.append(1), group='orchestrator').poll_once()
    consumer(r, lambda event, conn: b.append(1), group='projection').poll_once()
    assert a == [1] and b == [1]


def test_claim_stale_takes_over_crashed_consumer(r):
    e = ev()
    RedisStreamSink(r).publish(e)
    dedupe = InMemoryDedupeStore()

    def boom(event, conn):
        raise RuntimeError('crash')
    consumer(r, boom, dedupe, name='dead-worker').poll_once()
    seen = []
    other = consumer(r, lambda event, conn: seen.append(event.event_id), dedupe, name='c2')
    try:
        report = other.claim_stale(min_idle_ms=0)
    except (redis.exceptions.ResponseError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f'fakeredis lacks XAUTOCLAIM support: {type(exc).__name__}')
    assert seen == [e.event_id] and report.processed == [e.event_id]
