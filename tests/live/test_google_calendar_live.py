"""LIVE Google Calendar test on a DEDICATED TEST calendar. Opt-in only; never runs in CI.

Runs only when ALL of these hold (otherwise skipped with the exact reason):
  ACCESSPILOT_LIVE_GOOGLE=1
  ACCESSPILOT_GOOGLE_CALENDAR_ID=<test calendar id, name contains "AccessPilot Test">
  a valid token from: python -m services.execution.adapters.google_calendar auth
Setup: docs/google-calendar-setup.md

What it does on the test calendar: creates one event with a fresh key, verifies it by an
independent read, re-runs without resending, updates the time, verifies, restores it, deletes it,
and confirms by read-back that it is gone.
"""
import uuid

import pytest

pytest.importorskip('googleapiclient', reason='optional Google client libraries not installed')

from shared.schemas import ExecutionRequest, RiskTier, TaskStep  # noqa: E402
from services.execution.adapters import google_calendar as gc  # noqa: E402
from services.execution.router import ExecutionRouter  # noqa: E402
from services.execution.write_journal import InMemoryWriteJournal  # noqa: E402
from services.recovery.compensate import compensate_write  # noqa: E402
from services.verifier.calendar_verifier import CalendarVerifier  # noqa: E402


@pytest.fixture(scope='module')
def live():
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
    gc.assert_test_calendar(service, config)  # hard failure, not skip, if pointed at a non-test calendar
    return service, config


def _req(key, args, action='create_calendar_event', step_id='create-event'):
    step = TaskStep(id=step_id, plan_version=1, action=action, application='google_calendar',
                    arguments=args, risk_tier=RiskTier.T1)
    return ExecutionRequest(task_id='live-test', step=step, idempotency_key=key)


def test_live_create_verify_rerun_update_restore_delete(live):
    service, config = live
    adapter = gc.GoogleCalendarApiAdapter(service, config)
    reader = gc.GoogleCalendarReader(service, config)
    router = ExecutionRouter([adapter], journal=InMemoryWriteJournal(), verifier=CalendarVerifier(reader))
    key = f'live-{uuid.uuid4().hex[:16]}'
    create = _req(key, {'title': 'AccessPilot live test (safe to delete)', 'date': '2026-12-31', 'start_time': '10:00'})
    try:
        out = router.execute(create)
        assert out.decision == 'VERIFIED', out.detail
        eid = out.verification.evidence['external_id']

        again = router.execute(create)
        assert again.decision == 'VERIFIED' and again.dispatch_count == 0

        upd = _req(f'{key}-upd', {'event_id': eid, 'start_time': '11:30'}, 'update_calendar_event', 'update-event')
        updated = router.execute(upd)
        assert updated.decision == 'VERIFIED' and updated.verification.evidence['record']['start_time'] == '11:30'
        restored = compensate_write(adapter, upd, updated.execution)
        assert restored.succeeded and restored.after['start_time'] == '10:00'
    finally:
        cleanup = compensate_write(adapter, create, router.execute(create).execution)
        assert reader.find(idempotency_key=key).status == 'ABSENT', cleanup.detail
