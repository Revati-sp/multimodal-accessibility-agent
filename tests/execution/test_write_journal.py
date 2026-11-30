import pytest

from shared.schemas import ExecutionRequest, RiskTier, TaskStep
from services.execution.write_journal import IdempotencyConflict, InMemoryWriteJournal, IntentStatus


def _req(key='key-00000001', date='2026-12-03', step_id='create-event'):
    step = TaskStep(id=step_id, plan_version=1, action='create_calendar_event', application='mock_calendar',
                    arguments={'title': 'Essay', 'date': date}, risk_tier=RiskTier.T1)
    return ExecutionRequest(task_id='t1', step=step, idempotency_key=key)


def test_intent_recorded_once_per_key():
    journal = InMemoryWriteJournal()
    first = journal.record_intent(_req())
    again = journal.record_intent(_req())
    assert first is again and first.status == IntentStatus.INTENDED
    assert len(journal.all()) == 1


def test_same_key_different_write_conflicts():
    journal = InMemoryWriteJournal(); journal.record_intent(_req())
    with pytest.raises(IdempotencyConflict):
        journal.record_intent(_req(date='2026-12-04'))


def test_transitions_recorded_and_terminal_is_final():
    journal = InMemoryWriteJournal(); journal.record_intent(_req())
    journal.transition('key-00000001', IntentStatus.DISPATCHED, route='API')
    journal.transition('key-00000001', IntentStatus.UNCERTAIN, route='API')
    intent = journal.transition('key-00000001', IntentStatus.VERIFIED, external_id='evt-1')
    assert intent.external_id == 'evt-1' and intent.dispatch_count == 1
    assert [h['status'] for h in intent.history] == ['INTENDED', 'DISPATCHED', 'UNCERTAIN', 'VERIFIED']
    with pytest.raises(ValueError):
        journal.transition('key-00000001', IntentStatus.DISPATCHED)
