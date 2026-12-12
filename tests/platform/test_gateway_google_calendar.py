"""Gateway -> planner -> approval -> Google Calendar route -> independent Google read-back, OFFLINE.

The Google API is the in-memory fake from tests/execution/fake_google_calendar.py (no network, no
credentials). The student portal is the in-process mock testbed. The real adapter, reader,
CalendarVerifier, router, write journal, approval ledger, orchestrator and gateway are used.
The live version of this flow is tests/live/test_gateway_google_live.py (opt-in).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip('googleapiclient', reason='optional Google client libraries not installed')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'execution'))

from fake_google_calendar import FakeGoogleCalendar  # noqa: E402

from services.execution.adapters.google_calendar import GoogleCalendarConfig  # noqa: E402
from services.execution.approvals import ExecutionPolicy  # noqa: E402
from services.execution.factory import google_router  # noqa: E402
from services.gateway.dispatch import dispatch_task, reversible_writes_allowed  # noqa: E402
from services.gateway.main import calendar_application  # noqa: E402
from services.gateway.platform import Platform  # noqa: E402
from test_gateway_auto_dispatch import APP, DEMO, Rig, approve, get, gw, hdr, kinds, steps  # noqa: E402,F401

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
CAL = 'test-cal@group.calendar.google.com'


class GoogleRig(Rig):
    """Mock portal (testbed) + Google route on the fake API, sharing one journal and approval ledger."""

    def __init__(self, tmp_path, *, allow_t1_mock=True, **kw):
        super().__init__(allow_t1=allow_t1_mock, **kw)
        self.google = FakeGoogleCalendar()
        self.config = GoogleCalendarConfig(calendar_id=CAL, token_path=tmp_path / 'token.json')
        self.service.routers['google_calendar'] = google_router(
            self.google, self.config, journal=self.journal, approvals=self.ledger,
            policy=ExecutionPolicy(allow_t1_writes=False))

    def google_events(self):
        return self.google.live_events(CAL)

    def inserts(self):
        return sum(1 for op, _ in self.google.calls if op == 'insert')


def wire(rig):
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True)


def apps(view):
    return {s['id']: s['application'] for s in view['plan']['steps']}


# ---- calendar selection --------------------------------------------------------------------------------
def test_gateway_selects_google_only_when_its_router_exists(tmp_path):
    assert calendar_application(Platform()) is None                        # no execution: plan unchanged
    assert calendar_application(Platform(execution_service=Rig().service)) == 'mock_calendar'
    assert calendar_application(Platform(execution_service=GoogleRig(tmp_path).service)) == 'google_calendar'


def test_mock_mode_plan_still_uses_the_mock_calendar(gw):
    rig = Rig()
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    assert apps(get(gw, h, tid)) == {'read-deadline': 'student_portal', 'create-event': 'mock_calendar',
                                     'verify-event': 'mock_calendar'}


def test_google_writes_need_approval_even_when_mock_t1_writes_are_auto_allowed(tmp_path):
    rig = GoogleRig(tmp_path, allow_t1_mock=True)
    assert rig.service.routers['mock_calendar'].policy.allow_t1_writes is True
    assert reversible_writes_allowed(rig.service) is False


# ---- the full flow on the Google route --------------------------------------------------------------------
def test_google_flow_approval_one_event_independent_readback_completed(gw, tmp_path):
    rig = GoogleRig(tmp_path)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    view = get(gw, h, tid)
    assert apps(view) == {'read-deadline': 'student_portal', 'create-event': 'google_calendar',
                          'verify-event': 'google_calendar'}
    assert view['plan']['steps'][0]['arguments'] == {'course': 'CS 601'}
    assert view['status'] == 'AWAITING_APPROVAL' and rig.google_events() == [] and rig.inserts() == 0

    assert approve(gw, h, tid).status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED'
    assert steps(view) == {'read-deadline': 'VERIFIED', 'create-event': 'VERIFIED', 'verify-event': 'VERIFIED'}
    (event,) = rig.google_events()
    a = rig.assignment
    assert event['summary'] == f'CS 601 {a.title}'
    assert event['start']['dateTime'].startswith(f'{a.due_date}T{a.due_time}')
    assert rig.state.events == {}                                    # nothing went to the mock calendar
    assert rig.inserts() == 1
    reads = [op for op, _ in rig.google.calls if op in ('list', 'get')]
    assert len(reads) >= 2                                           # write read-back + verify step
    k = kinds(view)
    assert k.index('task.completed') > max(i for i, e in enumerate(view['journal']) if e.get('step_id') == 'verify-event')

    # re-dispatch and repeated approval: no second event, no second insert
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert approve(gw, h, tid).status_code == 409
    assert len(rig.google_events()) == 1 and rig.inserts() == 1


def test_lost_orchestrator_state_redispatch_is_not_a_duplicate(gw, tmp_path):
    rig = GoogleRig(tmp_path)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    approve(gw, h, tid)
    task = APP.state.task_store.get(tid)
    for step in task.plan.steps[1:]:
        step.status = step.status.__class__.PENDING
    task.status = task.status.__class__.READY
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert get(gw, h, tid)['status'] == 'COMPLETED'
    assert len(rig.google_events()) == 1 and rig.inserts() == 1


def test_google_timeout_after_save_is_reconciled_not_resent(gw, tmp_path):
    rig = GoogleRig(tmp_path)
    rig.google.insert_timeout_after_save = True
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    approve(gw, h, tid)
    assert get(gw, h, tid)['status'] == 'COMPLETED'
    assert len(rig.google_events()) == 1 and rig.inserts() == 1


def test_google_read_back_unavailable_escalates_and_never_completes(gw, tmp_path):
    rig = GoogleRig(tmp_path)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    rig.google.reads_unavailable = True
    approve(gw, h, tid)
    view = get(gw, h, tid)
    assert view['status'] == 'ESCALATED' and steps(view)['create-event'] == 'UNCERTAIN'
    assert 'task.completed' not in kinds(view) and rig.inserts() == 1
    dispatch_task(APP.state.task_store, rig.service, tid, 'alice', trigger='test')
    assert rig.inserts() == 1                                        # never blindly resent


def test_rejected_google_write_is_never_sent(gw, tmp_path):
    rig = GoogleRig(tmp_path)
    wire(rig)
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    assert approve(gw, h, tid, approved=False).status_code == 200
    assert get(gw, h, tid)['status'] == 'PAUSED' and rig.inserts() == 0 and rig.google_events() == []


def test_non_test_calendar_is_refused_by_the_existing_guard(tmp_path):
    from services.execution.adapters.google_calendar import assert_test_calendar
    fake = FakeGoogleCalendar()
    personal = GoogleCalendarConfig(calendar_id='personal@group.calendar.google.com', token_path=tmp_path / 't.json')
    with pytest.raises(PermissionError, match='AccessPilot Test'):
        assert_test_calendar(fake, personal)
    with pytest.raises(ValueError, match='primary'):
        GoogleCalendarConfig(calendar_id='primary', token_path=tmp_path / 't.json')


def test_factory_google_router_always_requires_approval(monkeypatch, tmp_path):
    """build_service_from_env with ACCESSPILOT_LIVE_GOOGLE=1, the Google client faked out."""
    import services.execution.adapters.google_calendar as gc
    from services.execution.factory import build_service_from_env
    fake = FakeGoogleCalendar()
    monkeypatch.setattr(gc, 'load_credentials', lambda config, interactive=False: object())
    monkeypatch.setattr(gc, 'build_service', lambda config, creds: fake)
    monkeypatch.setenv('ACCESSPILOT_GOOGLE_CALENDAR_ID', CAL)
    monkeypatch.setenv('GOOGLE_CALENDAR_TOKEN_PATH', str(tmp_path / 'token.json'))
    service = build_service_from_env(env={'ACCESSPILOT_TESTBED_URL': 'http://127.0.0.1:9',
                                          'ACCESSPILOT_ALLOW_IN_MEMORY': '1', 'ACCESSPILOT_ALLOW_T1_WRITES': '1',
                                          'ACCESSPILOT_LIVE_GOOGLE': '1'})
    assert service.routers['mock_calendar'].policy.allow_t1_writes is True
    assert service.routers['google_calendar'].policy.allow_t1_writes is False
    assert service.routers['google_calendar'].journal is service.routers['mock_calendar'].journal
    assert service.routers['google_calendar'].approvals is service.routers['mock_calendar'].approvals
