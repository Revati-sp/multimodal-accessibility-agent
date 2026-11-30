from shared.schemas import ExecutionRequest, ExecutionResult, RiskTier, TaskStep
from services.execution.adapters.base import ReadBack
from services.verifier.calendar_verifier import CalendarVerifier, ExpectedEvent
from services.recovery.reconcile import reconcile

KEY = 'key-00000001'


class FakeReader:
    source = 'fake_calendar'

    def __init__(self, read=None, exc=None):
        self.read, self.exc = read, exc

    def find(self, *, idempotency_key, external_id=None):
        if self.exc:
            raise self.exc
        return self.read


def _expected():
    step = TaskStep(id='create-event', plan_version=1, action='create_calendar_event',
                    application='mock_calendar', arguments={'title': 'Essay', 'date': '2026-12-03'},
                    risk_tier=RiskTier.T1)
    return ExpectedEvent.from_request(ExecutionRequest(task_id='t1', step=step, idempotency_key=KEY))


def _exec(outcome='SUCCESS', external_id='evt-1'):
    return ExecutionResult(task_id='t1', step_id='create-event', plan_version=1, route='API',
                           outcome=outcome, idempotency_key=KEY, external_id=external_id)


def _record(**over):
    return {'id': 'evt-1', 'title': 'Essay', 'date': '2026-12-03', 'idempotency_key': KEY, **over}


def test_matching_record_verified_with_evidence():
    v = CalendarVerifier(FakeReader(ReadBack('FOUND', (_record(),), 'fake_calendar'))).verify(_exec(), _expected())
    assert v.status == 'VERIFIED'
    assert v.evidence['record']['id'] == 'evt-1' and v.evidence['compared_fields'] == ['title', 'date']


def test_silent_save_failure_is_not_verified():
    # Adapter said SUCCESS but the authoritative store has nothing (S6).
    v = CalendarVerifier(FakeReader(ReadBack('ABSENT', (), 'fake_calendar'))).verify(_exec(), _expected())
    assert v.status == 'ABSENT'


def test_wrong_date_is_unknown_not_absent():
    v = CalendarVerifier(FakeReader(ReadBack('FOUND', (_record(date='2026-12-04'),)))).verify(_exec(), _expected())
    assert v.status == 'UNKNOWN' and v.evidence['reason'] == 'field_mismatch'


def test_reported_id_not_in_store_is_unknown():
    v = CalendarVerifier(FakeReader(ReadBack('FOUND', (_record(id='evt-2'),)))).verify(_exec(), _expected())
    assert v.status == 'UNKNOWN' and v.evidence['reason'] == 'external_id_mismatch'


def test_duplicates_escalate():
    reader = FakeReader(ReadBack('FOUND', (_record(), _record(id='evt-2'))))
    v = CalendarVerifier(reader).verify(_exec(external_id=None), _expected())
    assert v.status == 'UNKNOWN' and v.evidence['record_count'] == 2


def test_reader_down_or_error_is_unknown():
    assert CalendarVerifier(FakeReader(ReadBack('UNKNOWN'))).verify(_exec(), _expected()).status == 'UNKNOWN'
    assert CalendarVerifier(FakeReader(exc=TimeoutError())).verify(_exec(), _expected()).status == 'UNKNOWN'


def test_reconcile_unknown_never_resends_or_switches_route():
    r = reconcile(_exec('UNCERTAIN'), _expected(), CalendarVerifier(FakeReader(ReadBack('UNKNOWN'))))
    assert r.must_escalate and not r.may_resend_same_key and not r.may_switch_route


def test_reconcile_timeout_after_save_found_continues():
    r = reconcile(_exec('UNCERTAIN'), _expected(), CalendarVerifier(FakeReader(ReadBack('FOUND', (_record(),)))))
    assert r.verified and r.decision == 'CONTINUE' and not r.may_resend_same_key


def test_reconcile_proven_absent_allows_same_key_resend():
    r = reconcile(_exec('UNCERTAIN', None), _expected(), CalendarVerifier(FakeReader(ReadBack('ABSENT'))))
    assert r.decision == 'RETRY_SAME_IDEMPOTENCY_KEY' and r.may_resend_same_key and r.may_switch_route
