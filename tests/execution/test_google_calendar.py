"""Offline tests of the Google Calendar adapter against an in-memory fake API (no network, no account)."""
import re
from pathlib import Path

import pytest

pytest.importorskip('googleapiclient', reason='optional Google client libraries not installed; see requirements-execution.txt')

from shared.schemas import ExecutionRequest, RiskTier, TaskStep  # noqa: E402
from services.execution.adapters.google_calendar import (GoogleCalendarApiAdapter, GoogleCalendarConfig,  # noqa: E402
                                                         GoogleCalendarReader, REPO_ROOT, assert_test_calendar,
                                                         event_id_for_key, normalize_event)
from services.execution.router import ExecutionRouter  # noqa: E402
from services.execution.write_journal import InMemoryWriteJournal  # noqa: E402
from services.recovery.compensate import compensate_write  # noqa: E402
from services.verifier.calendar_verifier import CalendarVerifier  # noqa: E402

from fake_google_calendar import FakeGoogleCalendar  # noqa: E402

CAL = 'test-cal@group.calendar.google.com'
ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}


@pytest.fixture
def fake():
    return FakeGoogleCalendar()


@pytest.fixture
def config(tmp_path):
    return GoogleCalendarConfig(calendar_id=CAL, token_path=tmp_path / 'token.json')


def _router(fake, config, **kw):
    return ExecutionRouter([GoogleCalendarApiAdapter(fake, config)], journal=InMemoryWriteJournal(),
                           verifier=CalendarVerifier(GoogleCalendarReader(fake, config)), **kw)


def _req(key='key-00000001', args=ARGS, action='create_calendar_event', step_id='create-event'):
    step = TaskStep(id=step_id, plan_version=1, action=action, application='google_calendar',
                    arguments=dict(args), risk_tier=RiskTier.T1)
    return ExecutionRequest(task_id='t1', step=step, idempotency_key=key)


def _inserts(fake):
    return sum(1 for op, _ in fake.calls if op == 'insert')


# ---- config and safety guards -----------------------------------------------------------

def test_event_id_is_deterministic_and_api_valid():
    eid = event_id_for_key('key-00000001')
    assert eid == event_id_for_key('key-00000001') != event_id_for_key('key-00000002')
    assert re.fullmatch(r'[0-9a-v]{5,1024}', eid)


def test_config_refuses_primary_and_empty(tmp_path):
    for bad in ('', 'primary', 'PRIMARY'):
        with pytest.raises(ValueError):
            GoogleCalendarConfig(calendar_id=bad, token_path=tmp_path / 't.json')


def test_config_refuses_secrets_inside_repo(tmp_path):
    with pytest.raises(ValueError):
        GoogleCalendarConfig(calendar_id=CAL, token_path=REPO_ROOT / 'google-token.json')
    with pytest.raises(ValueError):
        GoogleCalendarConfig(calendar_id=CAL, credentials_path=REPO_ROOT / 'client_secret.json',
                             token_path=tmp_path / 't.json')


def test_config_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv('ACCESSPILOT_GOOGLE_CALENDAR_ID', CAL)
    monkeypatch.setenv('GOOGLE_CALENDAR_TOKEN_PATH', str(tmp_path / 'tok.json'))
    monkeypatch.setenv('ACCESSPILOT_TIMEZONE', 'Asia/Kolkata')
    cfg = GoogleCalendarConfig.from_env()
    assert (cfg.calendar_id, cfg.timezone, cfg.token_path) == (CAL, 'Asia/Kolkata', tmp_path / 'tok.json')


def test_only_marked_test_calendar_accepted(fake, tmp_path):
    assert assert_test_calendar(fake, GoogleCalendarConfig(calendar_id=CAL, token_path=tmp_path / 't'))['id'] == CAL
    with pytest.raises(PermissionError):
        assert_test_calendar(fake, GoogleCalendarConfig(calendar_id='personal@group.calendar.google.com',
                                                        token_path=tmp_path / 't'))


def test_adapter_only_handles_google_calendar(fake, config):
    adapter = GoogleCalendarApiAdapter(fake, config)
    assert adapter.can_handle(_req().step)
    mock_step = _req().step.model_copy(update={'application': 'mock_calendar'})
    assert not adapter.can_handle(mock_step)


# ---- create / verify / idempotency ------------------------------------------------------

def test_create_verified_by_independent_read(fake, config):
    out = _router(fake, config).execute(_req())
    assert out.decision == 'VERIFIED'
    [event] = fake.live_events(CAL)
    assert event['id'] == event_id_for_key('key-00000001')
    assert event['extendedProperties']['private']['accesspilot_key'] == 'key-00000001'
    assert event['start'] == {'dateTime': '2026-12-03T17:00:00', 'timeZone': 'America/Los_Angeles'}
    assert out.verification.evidence['record']['start_time'] == '17:00'


def test_all_day_event_when_no_time(fake, config):
    out = _router(fake, config).execute(_req(args={'title': 'Essay', 'date': '2026-12-03'}))
    assert out.decision == 'VERIFIED' and fake.live_events(CAL)[0]['end'] == {'date': '2026-12-04'}


def test_rerun_with_same_journal_sends_nothing(fake, config):
    router = _router(fake, config)
    router.execute(_req())
    again = router.execute(_req())
    assert again.decision == 'VERIFIED' and again.dispatch_count == 0 and _inserts(fake) == 1


def test_lost_journal_resend_is_rejected_by_google_not_duplicated(fake, config):
    _router(fake, config).execute(_req())
    out = _router(fake, config).execute(_req())  # fresh journal, e.g. after a crash
    assert out.decision == 'VERIFIED' and out.execution.evidence.get('idempotent_replay') is True
    assert len(fake.live_events(CAL)) == 1


def test_timeout_after_save_reconciled_without_resend(fake, config):
    fake.insert_timeout_after_save = True
    out = _router(fake, config).execute(_req())
    assert out.decision == 'VERIFIED' and out.attempts[0].outcome == 'UNCERTAIN'
    assert _inserts(fake) == 1 and len(fake.live_events(CAL)) == 1


def test_timeout_before_save_proven_absent_then_same_key_resent_once(fake, config):
    fake.insert_timeout_before_save = True
    out = _router(fake, config).execute(_req())
    assert out.decision == 'VERIFIED'
    assert [a.verification for a in out.attempts] == ['ABSENT', 'VERIFIED']
    assert _inserts(fake) == 2 and len(fake.live_events(CAL)) == 1


def test_same_route_resend_can_be_disabled(fake, config):
    fake.insert_timeout_before_save = True
    out = _router(fake, config, max_same_route_resends=0).execute(_req())
    assert out.decision == 'ROUTES_EXHAUSTED' and _inserts(fake) == 1 and fake.live_events(CAL) == []


def test_timeout_with_reads_down_escalates_and_never_resends(fake, config):
    fake.insert_timeout_after_save = True
    fake.reads_unavailable = True
    out = _router(fake, config).execute(_req())
    assert out.decision == 'ESCALATED' and _inserts(fake) == 1


def test_permission_error_fails_without_resend(fake, config):
    fake.insert_status = 403
    out = _router(fake, config).execute(_req())
    assert out.decision == 'ROUTES_EXHAUSTED' and out.attempts[0].error_category == 'NOT_AUTHORIZED'
    assert _inserts(fake) == 1


def test_server_error_is_uncertain_and_reconciled(fake, config):
    fake.insert_status = 500  # not saved in the fake; read-back proves absent -> one same-key resend
    out = _router(fake, config).execute(_req())
    assert out.decision == 'VERIFIED' and out.attempts[0].outcome == 'UNCERTAIN' and _inserts(fake) == 2


def test_invalid_time_rejected_before_sending(fake, config):
    out = _router(fake, config).execute(_req(args={**ARGS, 'start_time': '25:99'}))
    assert out.decision == 'ROUTES_EXHAUSTED' and out.attempts[0].error_category == 'REJECTED'
    assert _inserts(fake) == 0


# ---- update and compensation ------------------------------------------------------------

def test_update_time_keeps_day_then_compensation_restores(fake, config):
    router = _router(fake, config)
    eid = router.execute(_req()).verification.evidence['external_id']
    upd = _req(key='key-upd-0001', args={'event_id': eid, 'start_time': '16:00'},
               action='update_calendar_event', step_id='update-event')
    out = router.execute(upd)
    assert out.decision == 'VERIFIED' and out.verification.evidence['record']['date'] == '2026-12-03'
    comp = compensate_write(GoogleCalendarApiAdapter(fake, config), upd, out.execution)
    assert comp.succeeded and comp.after['start_time'] == '17:00'


def test_create_compensation_deletes_own_event_and_id_stays_reserved(fake, config):
    router = _router(fake, config)
    req = _req()
    out = router.execute(req)
    comp = compensate_write(GoogleCalendarApiAdapter(fake, config), req, out.execution)
    assert comp.succeeded and fake.live_events(CAL) == []
    retry = _router(fake, config).execute(req)  # same logical write after deletion
    assert retry.decision == 'ROUTES_EXHAUSTED' and fake.live_events(CAL) == []  # no silent recreate


def test_normalize_converts_to_configured_timezone():
    rec = normalize_event({'id': 'x', 'summary': 'E', 'start': {'dateTime': '2026-12-04T01:00:00Z'}},
                          'America/Los_Angeles')
    assert (rec['date'], rec['start_time']) == ('2026-12-03', '17:00')


def test_token_file_written_outside_repo_with_private_permissions(tmp_path, monkeypatch):
    import services.execution.adapters.google_calendar as gc

    class Creds:
        valid = False; expired = False; refresh_token = None  # noqa: E702
        def to_json(self): return '{"token": "fake"}'  # noqa: E704

    class Flow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes): return cls()  # noqa: E704
        def run_local_server(self, **kw): return Creds()  # noqa: E704

    import google_auth_oauthlib.flow
    monkeypatch.setattr(google_auth_oauthlib.flow, 'InstalledAppFlow', Flow)
    secret = tmp_path / 'client_secret.json'; secret.write_text('{}')  # noqa: E702
    cfg = GoogleCalendarConfig(calendar_id=CAL, credentials_path=secret, token_path=tmp_path / 'sub' / 'token.json')
    gc.load_credentials(cfg, interactive=True)
    assert (cfg.token_path.stat().st_mode & 0o777) == 0o600
    assert not str(cfg.token_path.resolve()).startswith(str(REPO_ROOT))
    with pytest.raises(PermissionError):
        gc.load_credentials(GoogleCalendarConfig(calendar_id=CAL, token_path=tmp_path / 'missing.json'))
