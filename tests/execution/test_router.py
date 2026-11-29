"""Router + reconciliation against the offline testbed (mock only, no browser, no network).

The DOM route here is testbed.form_post_adapter (simulated, no browser). Ground truth is read
from TestbedState directly, never through the code under test.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from shared.schemas import ExecutionRequest, RiskTier, StepStatus, TaskStep
from services.execution.adapters.base import ActionAdapter, ReadBack
from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.adapters.mock_portal_api import MockPortalApiAdapter
from services.execution.approvals import ApprovalGrant, InMemoryApprovalLedger, arguments_digest
from services.execution.router import ExecutionRouter, summarize
from services.execution.write_journal import IdempotencyConflict, InMemoryWriteJournal, IntentStatus
from services.recovery.compensate import compensate_write
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader
from testbed.app import create_app
from testbed.form_post_adapter import FormPostCalendarAdapter
from testbed.state import TestbedState

ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}

# Adapters pass bounded per-request timeouts (needed against a real server); Starlette's
# in-process TestClient ignores them and warns. Filtered here only.
pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


def _setup(scenario='S1', *, verify=True, ui_reader=True, approvals=None, extra=()):
    state = TestbedState(); state.reset(seed=1, scenario=scenario)
    client = TestClient(create_app(state))
    readers = [MockCalendarRestReader(client)] + ([MockCalendarUiReader(client)] if ui_reader else [])
    journal = InMemoryWriteJournal()
    router = ExecutionRouter([*extra, MockCalendarApiAdapter(client), FormPostCalendarAdapter(client),
                              MockPortalApiAdapter(client)],
                             journal=journal, verifier=CalendarVerifier(CompositeReader(readers)) if verify else None,
                             approvals=approvals, verify_writes=verify)
    return router, state, journal, client


def _req(key='key-00000001', args=ARGS, tier=RiskTier.T1, action='create_calendar_event',
         application='mock_calendar', step_id='create-event'):
    step = TaskStep(id=step_id, plan_version=1, action=action, application=application,
                    arguments=dict(args), risk_tier=tier)
    return ExecutionRequest(task_id='t1', step=step, idempotency_key=key)


# ---- fault scenarios with the verifying router ---------------------------------------------

def test_s1_normal_verified_by_read_back():
    router, state, journal, _ = _setup('S1')
    out = router.execute(_req())
    assert out.decision == 'VERIFIED' and out.suggested_step_status == StepStatus.VERIFIED
    assert [a.route for a in out.attempts] == ['API']
    assert len(state.events) == 1
    assert out.verification.evidence['record']['title'] == ARGS['title']
    assert journal.get('key-00000001').status == IntentStatus.VERIFIED


def test_s2_api_down_falls_back_to_dom_after_proven_absent():
    router, state, _, _ = _setup('S2')
    out = router.execute(_req())
    assert out.decision == 'VERIFIED' and [a.route for a in out.attempts] == ['API', 'DOM']
    assert out.attempts[0].verification == 'ABSENT'
    assert len(state.events) == 1 and state.write_log[0]['via'] == 'UI'


def test_s4_partial_save_is_reconciled_no_dom_duplicate():
    router, state, _, _ = _setup('S4')
    out = router.execute(_req())
    assert out.decision == 'VERIFIED'
    assert [a.route for a in out.attempts] == ['API']  # DOM never dispatched
    assert out.attempts[0].outcome == 'FAILED'          # adapter said failed; read-back found it
    assert len(state.events) == 1


def test_s4_without_independent_read_path_escalates_instead_of_retrying():
    router, state, journal, _ = _setup('S4', ui_reader=False)
    out = router.execute(_req())
    assert out.decision == 'ESCALATED' and out.suggested_step_status == StepStatus.UNCERTAIN
    assert [a.route for a in out.attempts] == ['API']
    assert len(state.events) == 1
    assert journal.get('key-00000001').status == IntentStatus.ESCALATED


def test_s6_silent_save_failure_is_never_reported_done():
    router, state, _, _ = _setup('S6')
    out = router.execute(_req())
    assert out.decision == 'ROUTES_EXHAUSTED' and out.suggested_step_status == StepStatus.FAILED
    assert out.attempts[-1].outcome == 'SUCCESS' and out.attempts[-1].verification == 'ABSENT'
    assert state.events == {}


def test_s7_timeout_after_save_exactly_one_event_and_rerun_does_not_resend():
    router, state, _, _ = _setup('S7')
    out = router.execute(_req())
    assert out.decision == 'VERIFIED' and out.attempts[0].outcome == 'UNCERTAIN'
    again = router.execute(_req())  # orchestrator retry / restart with same logical write
    assert again.decision == 'VERIFIED' and again.dispatch_count == 0
    assert len(state.events) == 1 and len(state.write_log) == 1


def test_s8_crash_after_submit_reconciled_via_read_back():
    router, state, _, _ = _setup('S8')
    out = router.execute(_req())
    assert out.decision == 'VERIFIED'
    assert out.attempts[-1].route == 'DOM' and out.attempts[-1].outcome == 'UNCERTAIN'
    assert len(state.events) == 1


# ---- B4 baseline (router WITHOUT verification) reproduces the problems -------------------

def test_b4_baseline_s4_duplicates_write():
    router, state, _, _ = _setup('S4', verify=False)
    out = router.execute(_req())
    assert out.decision == 'UNVERIFIED_BASELINE'
    assert len(state.events) == 2  # partial API save + DOM resend = duplicate


def test_b4_baseline_s6_false_done():
    router, state, _, _ = _setup('S6', verify=False)
    assert router.execute(_req()).decision == 'UNVERIFIED_BASELINE' and state.events == {}


def test_b4_baseline_s7_duplicates_write():
    router, state, _, _ = _setup('S7', verify=False)
    router.execute(_req())
    assert len(state.events) == 2


def test_production_router_requires_verifier():
    with pytest.raises(ValueError):
        ExecutionRouter([], journal=InMemoryWriteJournal(), verifier=None)


# ---- authorization, journal, invalid input ------------------------------------------------

def test_t2_without_grant_blocked_and_nothing_sent():
    router, state, journal, _ = _setup('S1', approvals=InMemoryApprovalLedger())
    req = _req(tier=RiskTier.T2).model_copy(update={'approved': True})
    out = router.execute(req)
    assert out.decision == 'NOT_AUTHORIZED' and out.dispatch_count == 0
    assert state.events == {} and journal.get('key-00000001') is None


def test_t2_with_bound_grant_executes():
    ledger = InMemoryApprovalLedger()
    ledger.add(ApprovalGrant('a1', 'u1', 't1', 'create-event', 1, 'create_calendar_event',
                             arguments_digest(ARGS), datetime.now(timezone.utc) + timedelta(minutes=5)))
    router, state, _, _ = _setup('S1', approvals=ledger)
    assert router.execute(_req(tier=RiskTier.T2)).decision == 'VERIFIED' and len(state.events) == 1


def test_t3_never_executes():
    router, state, _, _ = _setup('S1')
    assert router.execute(_req(tier=RiskTier.T3)).decision == 'NOT_AUTHORIZED' and state.events == {}


def test_reused_key_for_different_write_is_blocked():
    router, state, _, _ = _setup('S1')
    router.execute(_req())
    out = router.execute(_req(args={**ARGS, 'date': '2026-12-09'}))
    assert out.decision == 'IDEMPOTENCY_CONFLICT' and len(state.events) == 1


def test_missing_expected_fields_rejected_before_any_write():
    router, state, _, _ = _setup('S1')
    out = router.execute(_req(args={'title': 'No date'}))
    assert out.decision == 'INVALID_REQUEST' and state.events == {}


class _ExplodingAdapter(ActionAdapter):
    """Saves the event via the testbed, then raises an unexpected exception."""
    route, name = 'API', 'exploding'

    def __init__(self, state):
        self.state = state

    def can_handle(self, step):
        return step.action == 'create_calendar_event'

    def execute(self, request):
        a = request.step.arguments
        self.state.create_event(title=a['title'], date=a['date'], start_time=a.get('start_time'),
                                idempotency_key=request.idempotency_key, via='API')
        raise RuntimeError('adapter bug')

    def read_back(self, request, external_id=None):
        return ReadBack('UNKNOWN')


def test_unexpected_adapter_exception_is_uncertain_then_reconciled():
    state = TestbedState(); state.reset(1, 'S1')
    client = TestClient(create_app(state))
    router = ExecutionRouter([_ExplodingAdapter(state), MockCalendarApiAdapter(client)],
                             journal=InMemoryWriteJournal(),
                             verifier=CalendarVerifier(MockCalendarRestReader(client)))
    out = router.execute(_req())
    assert out.decision == 'VERIFIED' and out.attempts[0].outcome == 'UNCERTAIN'
    assert len(out.attempts) == 1 and len(state.events) == 1


# ---- reads -------------------------------------------------------------------------------

def test_read_deadline_from_portal():
    router, state, _, _ = _setup('S1')
    target = state.assignments[0]
    out = router.execute(_req(key='read-key-0001', args={'assignment_id': target.id}, tier=RiskTier.T0,
                              action='read_deadline', application='student_portal', step_id='read-deadline'))
    assert out.decision == 'READ_OK'
    assert out.execution.evidence['assignment']['due_date'] == target.due_date


def test_read_deadline_never_guesses_when_ambiguous():
    router, _, _, _ = _setup('S1')
    out = router.execute(_req(key='read-key-0002', args={}, tier=RiskTier.T0, action='read_deadline',
                              application='student_portal', step_id='read-deadline'))
    assert out.decision == 'READ_FAILED' and out.execution.evidence['reason'] == 'ambiguous'


# ---- update + scoped compensation --------------------------------------------------------

def test_update_verified_then_compensation_restores_before_state():
    router, state, journal, client = _setup('S1')
    eid = router.execute(_req()).verification.evidence['external_id']
    upd = _req(key='key-upd-0001', args={'event_id': eid, 'date': '2026-12-05'},
               action='update_calendar_event', step_id='update-event')
    out = router.execute(upd)
    assert out.decision == 'VERIFIED' and state.events[eid]['date'] == '2026-12-05'
    comp = compensate_write(MockCalendarApiAdapter(client), upd, out.execution, journal)
    assert comp.succeeded and comp.before['date'] == '2026-12-05' and comp.after['date'] == '2026-12-03'
    assert state.events[eid]['date'] == '2026-12-03'
    assert journal.get('key-upd-0001').status == IntentStatus.COMPENSATED


def test_create_compensation_deletes_only_own_event():
    router, state, journal, client = _setup('S1')
    state.create_event(title='Someone else', date='2026-12-03', start_time=None,
                       idempotency_key='other-key-0001', via='API')
    req = _req()
    out = router.execute(req)
    comp = compensate_write(MockCalendarApiAdapter(client), req, out.execution, journal)
    assert comp.succeeded and comp.before['title'] == ARGS['title']
    assert [e['idempotency_key'] for e in state.events.values()] == ['other-key-0001']


def test_summary_is_log_safe():
    router, _, _, _ = _setup('S1')
    s = summarize(router.execute(_req()))
    assert s['decision'] == 'VERIFIED' and ARGS['title'] not in str(s)


def test_rerun_after_compensation_is_refused_not_recreated():
    router, state, journal, client = _setup('S1')
    req = _req()
    out = router.execute(req)
    assert compensate_write(MockCalendarApiAdapter(client), req, out.execution, journal).succeeded
    again = router.execute(req)
    assert again.decision == 'IDEMPOTENCY_CONFLICT' and again.dispatch_count == 0
    assert len(state.events) == 0 and journal.get(req.idempotency_key).status == IntentStatus.COMPENSATED


def test_attempt_observer_sees_each_dispatch_and_cannot_break_execution():
    router, state, _, _ = _setup('S2')
    seen = []

    def observer(attempt):
        seen.append((attempt.route, attempt.verification))
        raise RuntimeError('observer bug')

    out = router.execute(_req(), on_attempt=observer)
    assert out.decision == 'VERIFIED' and seen == [('API', 'ABSENT'), ('DOM', 'VERIFIED')]
    assert len(state.events) == 1
