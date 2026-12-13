"""LIVE gateway -> planner -> approval -> Google TEST calendar -> independent Google read-back -> COMPLETED.

Opt-in only; never runs in CI. Skipped (with the reason) unless ALL of these hold:
  ACCESSPILOT_LIVE_GOOGLE=1
  ACCESSPILOT_GOOGLE_CALENDAR_ID=<id of the dedicated calendar whose name contains "AccessPilot Test">
  a valid token from: python -m services.execution.adapters.google_calendar auth
Setup: docs/google-calendar-setup.md (section 5 for this test).

Source of the deadline: the MOCK student portal (in-process testbed, seed 1, one CS 601 assignment).
External integration: the real Google test calendar. The planner is whatever MODEL_MODE selects
(mock = deterministic; live = the local LLM through the model router).

What it does on the test calendar: one task creates one event after approval; the event is read back
through the Google API by its idempotency key; the same task is dispatched again and the calendar
still holds one event; finally the event is deleted and the deletion confirmed by read-back.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip('googleapiclient', reason='optional Google client libraries not installed')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'platform'))

from services.execution.adapters import google_calendar as gc  # noqa: E402
from services.gateway.dispatch import dispatch_task  # noqa: E402
from services.gateway.platform import Platform  # noqa: E402
from test_gateway_auto_dispatch import APP, DEMO, approve, get, gw, hdr, steps  # noqa: E402,F401

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


@pytest.fixture
def google():
    if not gc.live_google_enabled():
        pytest.skip('live Google test not enabled: set ACCESSPILOT_LIVE_GOOGLE=1 (test account only)')
    try:
        config = gc.GoogleCalendarConfig.from_env()
    except ValueError as exc:
        pytest.skip(f'live Google config invalid: {exc}')
    try:
        creds = gc.load_credentials(config, interactive=False)
    except Exception as exc:
        pytest.skip(f'no usable Google token ({type(exc).__name__}); run the auth command in docs/google-calendar-setup.md')
    service = gc.build_service(config, creds)
    gc.assert_test_calendar(service, config)   # hard failure (not skip) if pointed at a non-test calendar
    return service, config


def _write_key(view, step_id):
    return next(e['idempotency_key'] for e in view['journal']
                if e['kind'] == 'step.ready' and e.get('step_id') == step_id)


def test_live_gateway_google_flow_one_verified_event(gw, google, monkeypatch):
    service, config = google
    reader = gc.GoogleCalendarReader(service, config)
    server = pytest.importorskip('testbed.server')
    for name in ('DATABASE_URL', 'REDIS_URL'):
        monkeypatch.delenv(name, raising=False)
    key = None
    with server.live_testbed() as (url, state):
        state.reset(seed=1, scenario='S1')
        target = next(a for a in state.assignments if a.course == 'CS 601')
        monkeypatch.setenv('AUTO_DISPATCH', '1')
        monkeypatch.setenv('ACCESSPILOT_ALLOW_IN_MEMORY', '1')
        monkeypatch.setenv('ACCESSPILOT_TESTBED_URL', url)
        APP.state.platform = Platform.from_env()                 # real factory: builds the Google router
        assert 'google_calendar' in APP.state.platform.execution_service.routers
        h = hdr(gw, 'alice')
        try:
            r = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)
            assert r.status_code == 201, r.text
            tid = r.json()['task_id']
            view = get(gw, h, tid)
            write = next(s for s in view['plan']['steps'] if s['action'] == 'create_calendar_event')
            assert {s['application'] for s in view['plan']['steps'] if s['action'] != 'read_deadline'} == {'google_calendar'}
            assert view['status'] == 'AWAITING_APPROVAL'           # approval before every Google write

            assert approve(gw, h, tid, step=write['id']).status_code == 200
            view = get(gw, h, tid)
            key = _write_key(view, write['id'])
            assert view['status'] == 'COMPLETED', view['status']
            assert set(steps(view).values()) == {'VERIFIED'}

            found = reader.find(idempotency_key=key)            # our own independent Google read
            assert found.status == 'FOUND' and len(found.records) == 1
            (event,) = found.records
            assert (event['title'], event['date'], event['start_time']) == (
                f'CS 601 {target.title}', target.due_date, target.due_time)

            dispatch_task(APP.state.task_store, APP.state.platform.execution_service, tid, 'alice', trigger='live-test')
            assert approve(gw, h, tid, step=write['id']).status_code == 409
            again = reader.find(idempotency_key=key)
            assert again.status == 'FOUND' and len(again.records) == 1   # no duplicate
        finally:
            if key is not None:                                  # delete only our own event(s)
                for record in reader.find(idempotency_key=key).records:
                    if record.get('idempotency_key') == key:
                        service.events().delete(calendarId=config.calendar_id, eventId=record['id']).execute(num_retries=0)
                assert reader.find(idempotency_key=key).status == 'ABSENT'
