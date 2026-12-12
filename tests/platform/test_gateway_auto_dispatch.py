"""Gateway -> orchestrator -> execution dispatch, MOCK testbed only (no Google Calendar, no LLM).

The gateway queues ``store.dispatch`` after create / approval / RESUME / CORRECT when AUTO_DISPATCH is on
and an ExecutionService exists. These tests drive the real gateway routes, the real (unpatched) mock
planner, the real orchestrator store and the real ExecutionService against the in-process testbed, and
check the testbed's own state (ground truth) rather than adapter claims.

The instruction names a course ("CS 601"); the planner passes it to ``read_deadline`` and the portal must
find exactly one assignment (testbed seed 1). The approval step comes from the execution policy: with T1
writes not auto-allowed (``ACCESSPILOT_ALLOW_T1_WRITES=0``) the calendar write waits for a bound approval.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import services.gateway.main as gateway
from services.execution.adapters.base import ReadBack
from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.adapters.mock_portal_api import MockPortalApiAdapter
from services.execution.approvals import ExecutionPolicy, InMemoryApprovalLedger
from services.execution.events import InMemoryEventSink
from services.execution.router import ExecutionRouter
from services.execution.service import ExecutionService
from services.execution.write_journal import InMemoryWriteJournal
from services.gateway.auth import AuthSettings, DevTokenSigner
from services.gateway.dispatch import dispatch_task
from services.gateway.platform import Platform
from services.orchestrator.core import MemoryTaskStore
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader
from testbed.app import create_app
from testbed.form_post_adapter import FormPostCalendarAdapter
from testbed.state import TestbedState

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
SECRET = 'test-secret-that-is-at-least-32-characters-long'
APP = gateway.app
DEMO = 'Read my CS 601 assignment deadline and add it to my calendar.'


# ---- fixtures ------------------------------------------------------------------------------------
class CountingReader(MockCalendarRestReader):
    """The verifier's independent REST read path, counting its reads of the calendar."""

    def __init__(self, client):
        super().__init__(client)
        self.reads = 0

    def find(self, **kw):
        self.reads += 1
        return super().find(**kw)


class BlindReader:
    """A read path that cannot see the calendar: the outcome of any write stays unknown."""
    source = 'blind'
    authoritative_for_absence = False

    def find(self, **kw):
        return ReadBack('UNKNOWN', (), self.source, 'reader unavailable')


class Rig:
    def __init__(self, scenario='S1', *, blind=False, allow_t1=False):
        self.state = TestbedState()
        self.state.reset(seed=1, scenario=scenario)
        client = TestClient(create_app(self.state))
        self.reader = CountingReader(client)
        readers = [BlindReader()] if blind else [self.reader, MockCalendarUiReader(client)]
        self.ledger = InMemoryApprovalLedger()
        self.journal = InMemoryWriteJournal()
        router = ExecutionRouter(
            [MockCalendarApiAdapter(client), FormPostCalendarAdapter(client), MockPortalApiAdapter(client)],
            journal=self.journal, verifier=CalendarVerifier(CompositeReader(readers)),
            approvals=self.ledger, policy=ExecutionPolicy(allow_t1_writes=allow_t1))
        self.service = ExecutionService({'mock_calendar': router, 'student_portal': router}, InMemoryEventSink())
        self.calls = []
        real = self.service.execute

        def execute(request):
            self.calls.append(request.step.id)
            return real(request)

        self.service.execute = execute
        self.assignment = next(a for a in self.state.assignments if a.course == 'CS 601')  # the only one at seed 1


@pytest.fixture
def gw():
    saved = (APP.state.task_store, APP.state.auth_settings, APP.state.token_signer, APP.state.platform)
    APP.state.task_store = MemoryTaskStore()
    APP.state.auth_settings = AuthSettings(mode='optional', dev_tokens_enabled=True)
    APP.state.token_signer = DevTokenSigner(SECRET)
    APP.state.platform = Platform.disabled()
    yield TestClient(APP)
    APP.state.task_store, APP.state.auth_settings, APP.state.token_signer, APP.state.platform = saved


def wire(rig, *, auto=True):
    APP.state.platform = Platform(execution_service=rig.service if rig else None, auto_dispatch=auto)


def hdr(c, user):
    t = c.post('/dev/token', json={'user_id': user}).json()['access_token']
    return {'Authorization': f'Bearer {t}'}


def create(c, h):
    r = c.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()['task_id']


def get(c, h, tid):
    r = c.get(f'/api/v1/tasks/{tid}', headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def steps(view):
    return {s['id']: s['status'] for s in view['plan']['steps']}


def approve(c, h, tid, step='create-event', approved=True, version=None):
    version = version or get(c, h, tid)['plan']['version']
    return c.post(f'/api/v1/tasks/{tid}/confirmations/{step}', json={'approved': approved, 'plan_version': version},
                  headers=h)


def interrupt(c, h, tid, kind, instruction=None):
    body = {'kind': kind, **({'instruction': instruction} if instruction else {})}
    return c.post(f'/api/v1/tasks/{tid}/interrupt', json=body, headers=h)


def kinds(view):
    return [e['kind'] for e in view['journal']]


# ---- the main mock end-to-end path ----------------------------------------------------------------
def test_create_approve_dispatch_verify_complete_without_duplicates(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')

    # 1. created; 2. dispatch ran the T0 read and stopped at the calendar write (T1 not auto-allowed)
    created = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)
    assert created.status_code == 201 and created.json()['status'] == 'CREATED'   # response = accepted state
    tid = created.json()['task_id']
    view = get(gw, h, tid)
    assert view['status'] == 'AWAITING_APPROVAL'
    assert steps(view) == {'read-deadline': 'VERIFIED', 'create-event': 'PENDING', 'verify-event': 'PENDING'}
    assert rig.calls == ['read-deadline'] and rig.state.events == {}
    assert 'approval.requested' in kinds(view)

    # 3. approve the calendar step; 4. dispatch continues on its own
    r = approve(gw, h, tid)
    assert r.status_code == 200
    view = get(gw, h, tid)
    assert rig.calls == ['read-deadline', 'create-event', 'verify-event']

    # 5. exactly one mock event, with the deadline read from the portal
    assert len(rig.state.events) == 1
    event = next(iter(rig.state.events.values()))
    a = rig.assignment
    assert (event['title'], event['date'], event['start_time']) == (f'{a.course} {a.title}', a.due_date, a.due_time)

    # 6. the verifier read the calendar itself; 7. completed only after the verify step verified
    assert rig.reader.reads >= 2                                   # write read-back + verify step
    assert steps(view) == {'read-deadline': 'VERIFIED', 'create-event': 'VERIFIED', 'verify-event': 'VERIFIED'}
    assert view['status'] == 'COMPLETED'
    k = kinds(view)
    verified = [e for e in view['journal'] if e['kind'] == 'step.verified']
    assert [e['step_id'] for e in verified][-1] == 'verify-event'
    assert k.index('task.completed') > max(i for i, e in enumerate(view['journal'])
                                           if e.get('step_id') == 'verify-event')
    assert k.count('task.completed') == 1

    # 8. repeated dispatch / repeated approval do not write again
    for _ in range(2):
        dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert approve(gw, h, tid).status_code == 409                  # step is no longer pending
    assert interrupt(gw, h, tid, 'RESUME').status_code == 409      # completed is terminal
    assert len(rig.state.events) == 1 and len(rig.state.write_log) == 1
    assert rig.calls == ['read-deadline', 'create-event', 'verify-event']
    assert kinds(get(gw, h, tid)).count('task.completed') == 1


def test_t1_write_runs_without_approval_when_policy_allows(gw):
    rig = Rig(allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED' and len(rig.state.events) == 1
    assert 'approval.requested' not in kinds(view)


def test_repeated_approval_before_dispatch_does_not_duplicate(gw):
    """Two approvals of the same step: the second is refused (step already ran), one event only."""
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert approve(gw, h, tid).status_code == 200
    assert approve(gw, h, tid).status_code == 409
    assert len(rig.state.events) == 1 and len(rig.state.write_log) == 1


def test_redispatch_after_lost_orchestrator_state_reconciles_instead_of_resending(gw):
    """Even if the orchestrator forgets the write ran (step reset to PENDING), the write journal's
    idempotency key makes execution read back instead of writing a second event."""
    rig = Rig(allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    task = APP.state.task_store.get(tid)
    assert task.status.value == 'COMPLETED'
    for step in task.plan.steps[1:]:
        step.status = step.status.__class__.PENDING
    task.status = task.status.__class__.READY
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert get(gw, h, tid)['status'] == 'COMPLETED'
    assert len(rig.state.events) == 1 and len(rig.state.write_log) == 1


# ---- approval gate ----------------------------------------------------------------------------------
def test_rejected_approval_pauses_and_nothing_is_written(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert approve(gw, h, tid, approved=False).status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'PAUSED' and steps(view)['create-event'] == 'BLOCKED'
    assert interrupt(gw, h, tid, 'RESUME').status_code == 200      # resume does not override the rejection
    view = get(gw, h, tid)
    assert steps(view)['create-event'] == 'BLOCKED' and view['status'] != 'COMPLETED'
    assert rig.calls == ['read-deadline'] and rig.state.events == {}


def test_expired_approval_is_not_used(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    store = APP.state.task_store
    past = datetime.now(timezone.utc) - timedelta(minutes=10)
    store.decide(tid, 'create-event', approved=True, user_id='alice', plan_version=1,
                 expires_at=past + timedelta(seconds=30), now=past)        # valid then, expired now
    dispatch_task(store, rig.service, tid, 'alice', trigger='test')
    view = get(gw, h, tid)
    assert view['status'] == 'AWAITING_APPROVAL' and steps(view)['create-event'] == 'PENDING'
    assert rig.calls == ['read-deadline'] and rig.state.events == {}
    assert approve(gw, h, tid).status_code == 200                           # a fresh approval works
    assert get(gw, h, tid)['status'] == 'COMPLETED' and len(rig.state.events) == 1


def test_approval_by_another_user_cannot_authorize_the_owner_task(gw):
    """Ownership isolation: bob cannot see, approve, resume or dispatch alice's task."""
    rig = Rig()
    wire(rig)
    alice, bob = hdr(gw, 'alice'), hdr(gw, 'bob')
    tid = create(gw, alice)
    assert gw.get(f'/api/v1/tasks/{tid}', headers=bob).status_code == 404
    assert approve(gw, bob, tid, version=1).status_code == 404
    assert interrupt(gw, bob, tid, 'RESUME').status_code == 404
    # A grant recorded for bob (bypassing the route) is still not alice's approval.
    store = APP.state.task_store
    store.decide(tid, 'create-event', approved=True, user_id='bob', plan_version=1,
                 expires_at=datetime.now(timezone.utc) + timedelta(minutes=5))
    dispatch_task(store, rig.service, tid, 'alice', trigger='test')
    view = get(gw, alice, tid)
    assert steps(view)['create-event'] == 'PENDING' and view['status'] == 'AWAITING_APPROVAL'
    assert rig.state.events == {}


# ---- pause / stop / resume / correct ----------------------------------------------------------------
def test_paused_task_is_not_dispatched_until_resume(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert interrupt(gw, h, tid, 'PAUSE').status_code == 200
    assert approve(gw, h, tid).status_code == 200                  # recorded, but the task is paused
    view = get(gw, h, tid)
    assert view['status'] == 'PAUSED' and rig.state.events == {}
    assert rig.calls == ['read-deadline']
    assert interrupt(gw, h, tid, 'RESUME').status_code == 200      # resume triggers dispatch
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED' and len(rig.state.events) == 1


def test_stopped_task_is_never_dispatched(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert interrupt(gw, h, tid, 'STOP').status_code == 200
    assert approve(gw, h, tid).status_code == 409
    assert interrupt(gw, h, tid, 'RESUME').status_code == 409
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert get(gw, h, tid)['status'] == 'CANCELLED'
    assert rig.calls == ['read-deadline'] and rig.state.events == {}


def test_correction_keeps_verified_read_and_needs_a_new_approval(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert get(gw, h, tid)['status'] == 'AWAITING_APPROVAL'
    r = interrupt(gw, h, tid, 'CORRECT', 'Actually make it a different reminder')
    assert r.status_code == 200
    view = get(gw, h, tid)
    assert view['plan']['version'] == 2 and view['status'] == 'PAUSED'    # orchestrator pauses on correct
    assert steps(view)['read-deadline'] == 'VERIFIED'                     # unrelated verified step kept
    assert approve(gw, h, tid, version=1).status_code == 409              # old approval is stale
    assert interrupt(gw, h, tid, 'RESUME').status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'AWAITING_APPROVAL' and rig.state.events == {}
    assert approve(gw, h, tid, version=2).status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED' and len(rig.state.events) == 1
    assert rig.calls == ['read-deadline', 'create-event', 'verify-event']  # the read was not repeated
    assert all(s['plan_version'] == 2 for s in view['plan']['steps'])


# ---- no execution service / flag off -----------------------------------------------------------------
@pytest.mark.parametrize('with_service,auto', [(False, True), (True, False)])
def test_without_service_or_flag_nothing_is_dispatched(gw, with_service, auto):
    rig = Rig()
    wire(rig if with_service else None, auto=auto)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    view = get(gw, h, tid)
    assert view['status'] == 'CREATED' and set(steps(view).values()) == {'PENDING'}
    assert approve(gw, h, tid).status_code == 200                  # still recorded, not executed
    assert interrupt(gw, h, tid, 'PAUSE').status_code == 200
    assert interrupt(gw, h, tid, 'RESUME').status_code == 200
    assert 'step.ready' not in kinds(get(gw, h, tid))
    assert rig.calls == [] and rig.state.events == {}


def test_auto_dispatch_flag_from_env(monkeypatch):
    for name in ('DATABASE_URL', 'REDIS_URL', 'ACCESSPILOT_TESTBED_URL'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('MODEL_MODE', 'mock')
    monkeypatch.delenv('AUTO_DISPATCH', raising=False)
    assert Platform.from_env().auto_dispatch is False
    monkeypatch.setenv('AUTO_DISPATCH', '1')
    platform = Platform.from_env()
    assert platform.auto_dispatch is True and platform.execution_service is None
    monkeypatch.setenv('AUTO_DISPATCH', 'yes')
    with pytest.raises(RuntimeError, match='AUTO_DISPATCH'):
        Platform.from_env()


# ---- verification decides completion ------------------------------------------------------------------
def test_failed_verification_fails_the_task(gw):
    """S6: every write route reports success but nothing is stored. The read-back proves it absent."""
    rig = Rig('S6', allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    view = get(gw, h, tid)
    assert view['status'] == 'FAILED'
    assert steps(view)['create-event'] == 'FAILED' and steps(view)['verify-event'] == 'PENDING'
    assert 'task.completed' not in kinds(view) and rig.state.events == {}
    assert 'verify-event' not in rig.calls


def test_adapter_success_with_unknown_read_back_escalates(gw):
    """The API saved the event and said SUCCESS, but no independent read can confirm it: not done,
    not resent."""
    rig = Rig(blind=True, allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    view = get(gw, h, tid)
    assert view['status'] == 'ESCALATED'
    assert steps(view)['create-event'] == 'UNCERTAIN' and steps(view)['verify-event'] == 'PENDING'
    assert 'task.completed' not in kinds(view)
    assert len(rig.state.write_log) == 1                          # one write, never blindly retried
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert get(gw, h, tid)['status'] == 'ESCALATED' and len(rig.state.write_log) == 1


def test_timeout_after_save_is_reconciled_not_duplicated(gw):
    """S7: the API saves, then times out. Execution reads back by key, finds it, and does not resend."""
    rig = Rig('S7', allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert get(gw, h, tid)['status'] == 'COMPLETED'
    assert len(rig.state.events) == 1 and len(rig.state.write_log) == 1


# ---- unpatched normal flow through the real factory + a live testbed server ----------------------------
def test_unpatched_normal_flow_through_gateway_reaches_completed(gw, monkeypatch):
    """Regression: the default planner, Platform.from_env() and build_service_from_env() against a real
    testbed HTTP server, configured like a demo run. Nothing in the plan is patched."""
    server = pytest.importorskip('testbed.server')
    for name in ('DATABASE_URL', 'REDIS_URL'):
        monkeypatch.delenv(name, raising=False)
    with server.live_testbed() as (url, state):
        state.reset(seed=1, scenario='S1')                  # seed 1: exactly one CS 601 assignment
        target = next(a for a in state.assignments if a.course == 'CS 601')
        assert [a.course for a in state.assignments].count('CS 601') == 1
        monkeypatch.setenv('MODEL_MODE', 'mock')
        monkeypatch.setenv('AUTO_DISPATCH', '1')
        monkeypatch.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
        monkeypatch.setenv('ACCESSPILOT_ALLOW_T1_WRITES', '0')
        monkeypatch.setenv('ACCESSPILOT_TESTBED_URL', url)
        APP.state.platform = Platform.from_env()
        h = hdr(gw, 'alice')

        r = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)          # 1. created
        assert r.status_code == 201
        tid = r.json()['task_id']
        view = get(gw, h, tid)
        read = view['plan']['steps'][0]
        assert read['arguments'] == {'course': 'CS 601'}                            # 2. planner selected it
        assert steps(view) == {'read-deadline': 'VERIFIED', 'create-event': 'PENDING', 'verify-event': 'PENDING'}
        assert view['status'] == 'AWAITING_APPROVAL' and state.events == {}         # 3. one read; 4. paused

        assert approve(gw, h, tid).status_code == 200                                # 5. approved
        view = get(gw, h, tid)
        assert view['status'] == 'COMPLETED'                                         # 8.
        assert steps(view) == {'read-deadline': 'VERIFIED', 'create-event': 'VERIFIED', 'verify-event': 'VERIFIED'}
        assert len(state.events) == 1 and len(state.write_log) == 1                  # 6. exactly once
        event = next(iter(state.events.values()))
        assert (event['title'], event['date'], event['start_time']) == (
            f'CS 601 {target.title}', target.due_date, target.due_time)
        verify = [e for e in view['journal'] if e['kind'] == 'step.verified' and e['step_id'] == 'verify-event']
        assert verify and verify[0]['outcome'] == 'VERIFIED'                         # 7. independent read

        dispatch_task(APP.state.task_store, APP.state.platform.execution_service, tid, 'alice', trigger='test')
        assert len(state.events) == 1 and len(state.write_log) == 1


# ---- the planner never guesses an assignment ------------------------------------------------------------
@pytest.mark.parametrize('instruction', [
    'Read my STAT 510 assignment deadline and add it to my calendar.',   # two STAT 510 assignments at seed 1
    'Add a reminder for my next assignment',                              # no course named, four assignments
    'Read my CS 999 assignment deadline and add it to my calendar.',     # no such course
], ids=['course-matches-two', 'no-course', 'unknown-course'])
def test_unclear_assignment_fails_safely_without_writing(gw, instruction):
    rig = Rig(allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    r = gw.post('/api/v1/tasks', json={'instruction': instruction}, headers=h)
    assert r.status_code == 201
    view = get(gw, h, r.json()['task_id'])
    assert view['status'] == 'FAILED' and steps(view)['read-deadline'] == 'FAILED'
    assert steps(view)['create-event'] == 'PENDING' and rig.calls == ['read-deadline']
    assert rig.state.events == {} and rig.state.write_log == []
    assert 'task.completed' not in kinds(view)


def test_two_courses_in_one_instruction_are_refused_at_planning(gw):
    rig = Rig(allow_t1=True)
    wire(rig)
    h = hdr(gw, 'alice')
    r = gw.post('/api/v1/tasks', json={'instruction': 'Add my CS 601 and STAT 510 deadlines'}, headers=h)
    assert r.status_code == 422 and 'ambiguous assignment' in r.json()['detail']
    assert rig.calls == [] and rig.state.events == {}


# ---- PostgreSQL task store (optional) -----------------------------------------------------------------
PG_URL = os.getenv('TEST_DATABASE_URL')


@pytest.mark.skipif(not PG_URL, reason='TEST_DATABASE_URL not set: durable auto-dispatch test skipped')
def test_postgres_store_create_approve_complete(gw):
    """Same flow on PostgresTaskStore + Postgres journal/ledger: the approval reaches execution through
    record_grant in the store's own transaction (no in-memory mirroring)."""
    pytest.importorskip('psycopg')
    alembic_config = pytest.importorskip('alembic.config')
    from alembic import command
    from services.orchestrator.approvals import PostgresApprovalLedger
    from services.orchestrator.durable import PostgresTaskStore
    from services.orchestrator.write_journal import PostgresWriteJournal
    cfg = alembic_config.Config('infra/alembic.ini')
    cfg.attributes['database_url'] = PG_URL
    command.upgrade(cfg, 'head')
    rig = Rig()
    router = rig.service.routers['mock_calendar']
    router.journal = PostgresWriteJournal(PG_URL)
    router.approvals = PostgresApprovalLedger(PG_URL)
    APP.state.task_store = PostgresTaskStore(PG_URL)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = create(gw, h)
    assert get(gw, h, tid)['status'] == 'AWAITING_APPROVAL'
    assert approve(gw, h, tid).status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED' and len(rig.state.events) == 1
    APP.state.task_store = APP.state.task_store.reopen()
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert get(gw, h, tid)['status'] == 'COMPLETED' and len(rig.state.write_log) == 1
