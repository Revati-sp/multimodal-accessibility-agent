"""ExecutionService + TaskEvents against the offline mock testbed (no browser, no network).

Ground truth is read from TestbedState directly, never through the code under test.
"""
import threading
import time
from datetime import datetime, timedelta, timezone

import pydantic
import pytest
from fastapi.testclient import TestClient

from shared.schemas import ExecutionRequest, RiskTier, StepStatus, TaskEvent, TaskStep
from services.execution.adapters.base import ActionAdapter, ReadBack, build_result
from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.adapters.mock_portal_api import MockPortalApiAdapter
from services.execution.approvals import ApprovalGrant, InMemoryApprovalLedger, arguments_digest
from services.execution.events import InMemoryEventSink, NextAction
from services.execution.router import ExecutionRouter
from services.execution.service import ExecutionService
from services.execution.write_journal import InMemoryWriteJournal, IntentStatus
from services.recovery.compensate import compensate_write
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader
from testbed.app import create_app
from testbed.form_post_adapter import FormPostCalendarAdapter
from testbed.state import TestbedState

ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}
pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


def _setup(scenario='S1', *, ui_reader=True, approvals=None, verify=True, journal=None, sink=None):
    state = TestbedState(); state.reset(seed=1, scenario=scenario)
    client = TestClient(create_app(state))
    readers = [MockCalendarRestReader(client)] + ([MockCalendarUiReader(client)] if ui_reader else [])
    journal = journal or InMemoryWriteJournal()
    router = ExecutionRouter([MockCalendarApiAdapter(client), FormPostCalendarAdapter(client),
                              MockPortalApiAdapter(client)], journal=journal,
                             verifier=CalendarVerifier(CompositeReader(readers)) if verify else None,
                             approvals=approvals, verify_writes=verify)
    sink = sink if sink is not None else InMemoryEventSink()
    service = ExecutionService({'mock_calendar': router, 'student_portal': router}, sink)
    return service, state, journal, sink, client


def _req(key='key-00000001', args=ARGS, tier=RiskTier.T1, action='create_calendar_event',
         application='mock_calendar', step_id='create-event', task_id='t1'):
    step = TaskStep(id=step_id, plan_version=1, action=action, application=application,
                    arguments=dict(args), risk_tier=tier)
    return ExecutionRequest(task_id=task_id, step=step, idempotency_key=key)


def _verify_req(write_key, extra=None, task_id='t1'):
    return _req(key=f'verify-{write_key}', args={'idempotency_key': write_key, **(extra or {})}, tier=RiskTier.T0,
                action='verify_calendar_event', step_id='verify-event', task_id=task_id)


def _final(outcome):
    finals = [e for e in outcome.events if e.payload['final']]
    assert len(finals) == 1 and outcome.events[-1] is finals[0], 'exactly one final event, last'
    return finals[0]


# ---- writes: scenario behaviour as seen through events -------------------------------------

def test_s1_create_emits_attempt_then_verified_final():
    service, state, journal, sink, _ = _setup('S1')
    out = service.execute(_req())
    assert (out.decision, out.step_status, out.next_action, out.retry_safe) == \
           ('VERIFIED', StepStatus.VERIFIED, NextAction.CONTINUE, False)
    assert [e.kind for e in out.events] == ['step.executed', 'step.verified']
    attempt, final = out.events
    assert attempt.payload == {**attempt.payload, 'final': False, 'attempt': 1, 'route': 'API',
                               'outcome': 'SUCCESS', 'verification': 'VERIFIED'}
    assert final.payload['external_id'] == out.verification.evidence['external_id']
    assert final.payload['routes_tried'] == ['API'] and final.payload['dispatch_count'] == 1
    assert sink.events == out.events and out.publish_failures == 0
    assert len(state.events) == 1 and journal.get('key-00000001').status == IntentStatus.VERIFIED


def test_s2_fallback_shows_both_attempts():
    service, state, _, _, _ = _setup('S2')
    out = service.execute(_req())
    assert out.decision == 'VERIFIED'
    attempts = [e.payload for e in out.events if not e.payload['final']]
    assert [(a['route'], a['verification']) for a in attempts] == [('API', 'ABSENT'), ('DOM', 'VERIFIED')]
    assert [a['attempt'] for a in attempts] == [1, 2]
    assert _final(out).payload['routes_tried'] == ['API', 'DOM'] and len(state.events) == 1


def test_s4_without_independent_reader_is_uncertain_and_not_retry_safe():
    service, state, _, _, _ = _setup('S4', ui_reader=False)
    out = service.execute(_req())
    final = _final(out)
    assert final.kind == 'step.uncertain' and out.step_status == StepStatus.UNCERTAIN
    assert out.next_action == NextAction.ESCALATE_TO_HUMAN and out.retry_safe is False
    assert final.payload['dispatch_count'] == 1 and final.payload['reason'] == 'source_unavailable'
    assert len(state.events) == 1  # partial save happened; nothing resent


def test_s6_silent_failure_is_failed_and_retry_safe_never_done():
    service, state, _, _, _ = _setup('S6')
    out = service.execute(_req())
    final = _final(out)
    assert final.kind == 'step.executed' and out.decision == 'ROUTES_EXHAUSTED'
    assert out.step_status == StepStatus.FAILED and out.retry_safe is True
    assert not any(e.kind == 'step.verified' for e in out.events) and len(state.events) == 0


def test_s7_rerun_dispatches_nothing_and_emits_only_final():
    service, state, _, _, _ = _setup('S7')
    first = service.execute(_req())
    again = service.execute(_req())
    assert first.decision == again.decision == 'VERIFIED'
    assert [e.kind for e in again.events] == ['step.verified']
    assert again.events[0].payload['dispatch_count'] == 0 and len(state.events) == 1


def test_b4_baseline_is_reported_uncertain_never_verified():
    service, _, _, _, _ = _setup('S1', verify=False)
    out = service.execute(_req())
    assert out.decision == 'UNVERIFIED_BASELINE' and _final(out).kind == 'step.uncertain'


# ---- authorization ------------------------------------------------------------------------

def test_t2_without_grant_requests_approval_with_digest_and_sends_nothing():
    service, state, journal, _, _ = _setup('S1')
    out = service.execute(_req(tier=RiskTier.T2))
    final = _final(out)
    assert [e.kind for e in out.events] == ['approval.requested']
    assert out.next_action == NextAction.REQUEST_APPROVAL and out.step_status == StepStatus.BLOCKED
    assert final.payload['arguments_digest'] == arguments_digest(ARGS) and final.payload['risk_tier'] == 'T2'
    assert len(state.events) == 0 and journal.get('key-00000001') is None


def test_t2_after_bound_grant_runs():
    ledger = InMemoryApprovalLedger()
    ledger.add(ApprovalGrant('ap-1', 'user-1', 't1', 'create-event', 1, 'create_calendar_event',
                             arguments_digest(ARGS), datetime.now(timezone.utc) + timedelta(minutes=5)))
    service, state, _, _, _ = _setup('S1', approvals=ledger)
    assert service.execute(_req(tier=RiskTier.T2)).decision == 'VERIFIED' and len(state.events) == 1


def test_t3_interrupts_for_human_takeover():
    service, state, _, _, _ = _setup('S1')
    out = service.execute(_req(tier=RiskTier.T3))
    assert _final(out).kind == 'task.interrupted' and out.next_action == NextAction.HUMAN_TAKEOVER
    assert len(state.events) == 0


def test_key_reused_for_different_write_is_blocked():
    service, state, _, _, _ = _setup('S1')
    service.execute(_req())
    out = service.execute(_req(args={**ARGS, 'title': 'Different'}))
    assert out.decision == 'IDEMPOTENCY_CONFLICT' and _final(out).kind == 'task.updated'
    assert out.next_action == NextAction.FIX_REQUEST and len(state.events) == 1


def test_unconfigured_application_is_invalid_not_executed():
    service, _, _, _, _ = _setup('S1')
    out = service.execute(_req(application='google_calendar'))
    assert out.decision == 'INVALID_REQUEST' and 'google_calendar' in out.detail
    assert [e.kind for e in out.events] == ['task.updated']


# ---- reads -------------------------------------------------------------------------------

def test_read_deadline_data_returned_to_caller_not_put_on_event_stream():
    service, state, _, _, _ = _setup('S1')
    target = state.assignments[0]
    out = service.execute(_req(key='read-key-0001', args={'assignment_id': target.id}, tier=RiskTier.T0,
                               action='read_deadline', application='student_portal', step_id='read-deadline'))
    assert out.decision == 'READ_OK' and _final(out).kind == 'step.verified'
    assert out.execution.evidence['assignment']['due_date'] == target.due_date
    assert target.title not in str([e.payload for e in out.events])


# ---- verify_calendar_event -------------------------------------------------------------------

def test_verify_step_uses_journaled_expectation():
    service, _, _, _, _ = _setup('S1')
    service.execute(_req())
    out = service.execute(_verify_req('key-00000001'))
    assert out.decision == 'VERIFIED' and _final(out).kind == 'step.verified'
    assert out.verification.evidence['compared_fields'] == ['title', 'date', 'start_time']
    assert out.execution is None and out.routed is None


def test_verify_step_without_journal_uses_its_own_arguments():
    service, state, _, _, _ = _setup('S1')
    state.create_event(title=ARGS['title'], date=ARGS['date'], start_time=ARGS['start_time'],
                       idempotency_key='lost-key-0001', via='API')
    ok = service.execute(_verify_req('lost-key-0001', ARGS))
    assert ok.decision == 'VERIFIED'
    wrong = service.execute(_verify_req('lost-key-0001', {**ARGS, 'date': '2026-12-04'}))
    assert wrong.decision == 'ESCALATED' and wrong.verification.evidence['reason'] == 'field_mismatch'
    assert wrong.retry_safe is False


def test_verify_step_absent_is_retry_safe_and_rerun_write_creates_once():
    service, state, journal, _, _ = _setup('S1')
    out = service.execute(_verify_req('never-written-01', ARGS))
    assert (out.decision, out.step_status, out.retry_safe) == ('ABSENT', StepStatus.FAILED, True)
    assert _final(out).kind == 'step.executed' and journal.get('never-written-01') is None  # verify writes nothing
    rerun = service.execute(_req(key='never-written-01'))
    again = service.execute(_req(key='never-written-01'))
    assert rerun.decision == again.decision == 'VERIFIED' and again.routed.dispatch_count == 0
    assert len(state.events) == 1


def test_verify_step_promotes_escalated_write_once_a_reader_can_see_it():
    journal = InMemoryWriteJournal()
    blind, state, _, _, client = _setup('S4', ui_reader=False, journal=journal)
    assert blind.execute(_req()).decision == 'ESCALATED'
    seeing = ExecutionRouter([MockCalendarApiAdapter(client)], journal=journal,
                             verifier=CalendarVerifier(CompositeReader([MockCalendarUiReader(client)])))
    out = ExecutionService({'mock_calendar': seeing}, InMemoryEventSink()).execute(_verify_req('key-00000001'))
    assert out.decision == 'VERIFIED' and journal.get('key-00000001').status == IntentStatus.VERIFIED
    assert len(state.events) == 1


def test_verify_step_rejects_missing_key_and_other_tasks_write():
    service, _, _, _, _ = _setup('S1')
    service.execute(_req())
    no_key = service.execute(_req(key='verify-nokey', args={}, tier=RiskTier.T0,
                                  action='verify_calendar_event', step_id='verify-event'))
    assert no_key.decision == 'INVALID_REQUEST' and 'idempotency_key' in no_key.detail
    other = service.execute(_verify_req('key-00000001', task_id='t2'))
    assert other.decision == 'INVALID_REQUEST' and 'different task' in other.detail


def test_compensated_write_verify_says_replan_and_rerun_is_refused():
    service, state, journal, _, client = _setup('S1')
    req = _req()
    done = service.execute(req)
    assert compensate_write(MockCalendarApiAdapter(client), req, done.execution, journal).succeeded
    check = service.execute(_verify_req('key-00000001'))
    assert (check.decision, check.next_action, check.retry_safe) == ('ABSENT', NextAction.REPLAN, False)
    rerun = service.execute(req)
    assert rerun.decision == 'IDEMPOTENCY_CONFLICT' and 'compensated' in rerun.detail
    assert len(state.events) == 0  # never silently recreated


# ---- whole plan, mock testbed -----------------------------------------------------------------

def test_full_mock_plan_read_create_verify():
    """read_deadline -> create_calendar_event (from the read data) -> verify_calendar_event."""
    service, state, _, sink, _ = _setup('S4')  # API saves then errors: must not duplicate
    target = state.assignments[0]
    read = service.execute(_req(key='plan-read-0001', args={'assignment_id': target.id}, tier=RiskTier.T0,
                                action='read_deadline', application='student_portal', step_id='read-deadline'))
    assert read.next_action == NextAction.CONTINUE
    a = read.execution.evidence['assignment']
    create_args = {'title': f'{a["course"]}: {a["title"]}', 'date': a['due_date'], 'start_time': a['due_time']}
    create = service.execute(_req(key='plan-create-01', args=create_args))
    assert create.decision == 'VERIFIED'
    verify = service.execute(_verify_req('plan-create-01'))
    assert verify.decision == 'VERIFIED'
    assert len(state.events) == 1 and next(iter(state.events.values()))['date'] == target.due_date
    finals = [e for e in sink.for_task('t1') if e.payload['final']]
    assert [e.payload['step_id'] for e in finals] == ['read-deadline', 'create-event', 'verify-event']
    assert all(e.payload['step_status'] == 'VERIFIED' for e in finals)


# ---- robustness ---------------------------------------------------------------------------------

class _BrokenSink:
    def __init__(self):
        self.calls = 0

    def publish(self, event):
        self.calls += 1
        raise ConnectionError('stream down')


def test_sink_outage_never_changes_or_repeats_the_write():
    sink = _BrokenSink()
    service, state, _, _, _ = _setup('S2', sink=sink)
    out = service.execute(_req())
    assert out.decision == 'VERIFIED' and len(state.events) == 1
    assert out.publish_failures == sink.calls == len(out.events) == 3  # 2 attempts + final, kept for re-publish


def test_events_are_valid_frozen_task_events_without_record_contents():
    for scenario in ('S1', 'S2', 'S4', 'S6', 'S7', 'S8'):
        service, _, _, _, _ = _setup(scenario)
        out = service.execute(_req())
        for event in out.events:
            assert TaskEvent.model_validate(event.model_dump()) == event
            assert event.schema_version == '1.0.0' and event.plan_version == 1
            assert ARGS['title'] not in str(event.payload), scenario
        assert len({e.event_id for e in out.events}) == len(out.events)


def test_accepts_dict_and_rejects_invalid_request():
    service, _, _, _, _ = _setup('S1')
    assert service.execute(_req().model_dump()).decision == 'VERIFIED'
    with pytest.raises(pydantic.ValidationError):
        service.execute({**_req().model_dump(), 'idempotency_key': 'short'})


def test_constructor_rejects_unknown_application():
    with pytest.raises(ValueError, match='unknown applications'):
        ExecutionService({'payments': object()})


# ---- concurrency: same key in two threads -----------------------------------------------------

class _SlowStore:
    def __init__(self):
        self.records, self.lock = {}, threading.Lock()


class _SlowFormAdapter(ActionAdapter):
    """No native idempotency (like a web form): two concurrent sends would make two events."""
    route, name = 'DOM', 'slow_form'

    def __init__(self, store):
        self.store, self.dispatches = store, 0

    def can_handle(self, step):
        return step.action == 'create_calendar_event'

    def execute(self, request):
        self.dispatches += 1
        time.sleep(0.05)
        with self.store.lock:
            rid = f'evt-{len(self.store.records) + 1}'
            self.store.records[rid] = {'id': rid, 'idempotency_key': request.idempotency_key,
                                       **{k: request.step.arguments.get(k) for k in ('title', 'date', 'start_time')}}
        return build_result(request, self.route, 'SUCCESS', external_id=rid)

    def read_back(self, request, external_id=None):
        return ReadBack('UNKNOWN')


class _StoreReader:
    source = 'slow_store'

    def __init__(self, store):
        self.store = store

    def find(self, *, idempotency_key=None, external_id=None):
        with self.store.lock:
            hits = tuple(r for r in self.store.records.values()
                         if (idempotency_key and r['idempotency_key'] == idempotency_key)
                         or (not idempotency_key and r['id'] == external_id))
        return ReadBack('FOUND' if hits else 'ABSENT', hits, self.source)


def test_concurrent_same_key_dispatches_once():
    store = _SlowStore()
    adapter = _SlowFormAdapter(store)
    router = ExecutionRouter([adapter], journal=InMemoryWriteJournal(),
                             verifier=CalendarVerifier(_StoreReader(store)))
    service = ExecutionService({'mock_calendar': router})
    results = []
    threads = [threading.Thread(target=lambda: results.append(service.execute(_req()))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.decision for r in results) == ['VERIFIED', 'VERIFIED']
    assert adapter.dispatches == 1 and len(store.records) == 1
