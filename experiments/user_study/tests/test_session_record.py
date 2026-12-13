"""Study-mode session recording: derived fields from task records and testbed ground truth.

Unit cases use hand-built task records. The integration cases drive the real gateway, orchestrator,
execution service and mock testbed in-process. No participant data is involved.
"""
import sys
from pathlib import Path

import pytest

from experiments.user_study.schema import validate_row
from experiments.user_study.session_record import (StudyModeOff, append_row, derive_system_fields, main,
                                                   require_study_mode, study_row)

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
KEY = 'k' * 64
ARGS = {'title': 'CS 601 Lab report', 'date': '2026-12-16', 'start_time': '17:00'}


def task(status, *, write=True, write_status='VERIFIED', verify_status='VERIFIED', extra_journal=()):
    steps = [{'id': 'r', 'action': 'read_deadline', 'status': 'VERIFIED'}]
    journal = [{'kind': 'task.created'}, {'kind': 'step.ready', 'step_id': 'r', 'plan_version': 1, 'action': 'read_deadline'}]
    if write:
        steps += [{'id': 'w', 'action': 'create_calendar_event', 'status': write_status},
                  {'id': 'v', 'action': 'verify_calendar_event', 'status': verify_status}]
        journal += [{'kind': 'approval.requested', 'step_id': 'w'},
                    {'kind': 'task.updated', 'action': 'APPROVE', 'step_id': 'w'},
                    {'kind': 'step.ready', 'step_id': 'w', 'plan_version': 1, 'action': 'create_calendar_event',
                     'idempotency_key': KEY, 'arguments': dict(ARGS)}]
    journal += list(extra_journal)
    return {'status': status, 'plan': {'steps': steps}, 'journal': journal}


def event(key=KEY, **changes):
    return {'id': 'evt-0001', **ARGS, 'idempotency_key': key, **changes}


def test_study_mode_is_required():
    with pytest.raises(StudyModeOff):
        require_study_mode({})
    with pytest.raises(StudyModeOff):
        require_study_mode({'ACCESSPILOT_STUDY_MODE': '0'})
    require_study_mode({'ACCESSPILOT_STUDY_MODE': '1'})


def test_cli_refuses_without_study_mode(monkeypatch, capsys):
    monkeypatch.delenv('ACCESSPILOT_STUDY_MODE', raising=False)
    assert main(['--participant', 'P001', '--study-task', 'UT1', '--task-id', 'x']) == 3
    assert 'ACCESSPILOT_STUDY_MODE=1' in capsys.readouterr().err


def test_completed_with_one_matching_event():
    f = derive_system_fields(task('COMPLETED'), {'events': [event()]})
    assert f['task_outcome'] == 'COMPLETED' and f['verification_result'] == 'VERIFIED'
    assert f['number_of_duplicate_events'] == 0 and f['false_done'] is False and f['whether_plan_was_approved'] is True


def test_duplicate_event_is_counted_and_is_false_done():
    f = derive_system_fields(task('COMPLETED'), {'events': [event(), event(id='evt-0002')]})
    assert f['number_of_duplicate_events'] == 1 and f['false_done'] is True


def test_completed_without_the_event_is_false_done():
    f = derive_system_fields(task('COMPLETED'), {'events': []})
    assert f['false_done'] is True


def test_completed_with_wrong_fields_is_false_done():
    f = derive_system_fields(task('COMPLETED'), {'events': [event(start_time='09:00')]})
    assert f['false_done'] is True


def test_other_tasks_events_are_ignored():
    f = derive_system_fields(task('COMPLETED'), {'events': [event(), event(key='other' * 13, id='evt-0009')]})
    assert f['number_of_duplicate_events'] == 0 and f['false_done'] is False


def test_stopped_before_write():
    f = derive_system_fields(task('CANCELLED', write=False), {'events': []})
    assert f['task_outcome'] == 'STOPPED' and f['verification_result'] == 'NOT_APPLICABLE'
    assert f['whether_plan_was_approved'] is None and f['false_done'] is False


def test_ambiguous_read_failure_is_safe_failure():
    t = task('FAILED', write=False)
    t['plan']['steps'][0]['status'] = 'FAILED'
    f = derive_system_fields(t, {'events': []})
    assert f['task_outcome'] == 'SAFE_FAILURE' and f['number_of_duplicate_events'] == 0


def test_escalated_uncertain_write():
    f = derive_system_fields(task('ESCALATED', write_status='UNCERTAIN', verify_status='PENDING'), {'events': [event()]})
    assert f['task_outcome'] == 'ESCALATED' and f['verification_result'] == 'UNKNOWN' and f['false_done'] is False


def test_unfinished_task_leaves_outcome_for_the_moderator():
    f = derive_system_fields(task('AWAITING_APPROVAL', write_status='PENDING', verify_status='PENDING'), {'events': []})
    assert f['task_outcome'] is None and f['_unfinished_status'] == 'AWAITING_APPROVAL'


def test_corrections_and_retries_are_counted():
    extra = [{'kind': 'task.interrupted', 'action': 'CORRECT'}, {'kind': 'task.interrupted', 'action': 'PAUSE'},
             {'kind': 'step.ready', 'step_id': 'w', 'plan_version': 1, 'action': 'create_calendar_event',
              'idempotency_key': KEY, 'arguments': dict(ARGS)}]
    f = derive_system_fields(task('COMPLETED', extra_journal=extra), {'events': [event()]})
    assert f['number_of_corrections'] == 1 and f['number_of_retries'] == 1


def test_row_never_contains_instruction_or_event_text():
    t = task('COMPLETED')
    t['instruction'] = 'Read my CS 601 assignment deadline'
    f = derive_system_fields(t, {'events': [event()]})
    f.pop('_unfinished_status')
    row = study_row('P001', 'UT1', f)
    text = str(row)
    assert 'CS 601' not in text and 'Lab report' not in text and KEY not in text
    _, problems = validate_row(row, 1)
    assert problems == []


def test_append_validates_and_writes_header_once(tmp_path):
    f = derive_system_fields(task('COMPLETED'), {'events': [event()]})
    f.pop('_unfinished_status')
    path = tmp_path / 'results.csv'
    append_row(path, study_row('P001', 'UT1', f))
    append_row(path, study_row('P002', 'UT1', f))
    lines = path.read_text().splitlines()
    assert len(lines) == 3 and lines[0].startswith('participant_id,')
    with pytest.raises(ValueError):
        study_row('Alice', 'UT1', f)


# ---- integration: real gateway + orchestrator + execution + mock testbed (in-process) --------------------
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'tests' / 'platform'))
from test_gateway_auto_dispatch import APP, DEMO, Rig, approve, get, gw, hdr  # noqa: E402,F401


def _record(gw, h, tid, rig):
    view = get(gw, h, tid)
    f = derive_system_fields(view, rig.state.ground_truth())
    f.pop('_unfinished_status')
    return f


def test_real_flow_ut1_is_recorded_as_verified_completion(gw):
    from services.gateway.platform import Platform
    rig = Rig()
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True)
    h = hdr(gw, 'p001')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    approve(gw, h, tid)
    f = _record(gw, h, tid, rig)
    assert f == {'task_outcome': 'COMPLETED', 'verification_result': 'VERIFIED', 'number_of_duplicate_events': 0,
                 'false_done': False, 'whether_plan_was_approved': True, 'number_of_corrections': 0,
                 'number_of_retries': 0}


def test_real_flow_ut6_timeout_after_save_has_no_duplicate(gw):
    from services.gateway.platform import Platform
    rig = Rig('S7')
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True)
    h = hdr(gw, 'p001')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    approve(gw, h, tid)
    f = _record(gw, h, tid, rig)
    assert f['task_outcome'] == 'COMPLETED' and f['number_of_duplicate_events'] == 0 and f['false_done'] is False


def test_real_flow_ut5_ambiguous_is_safe_failure(gw):
    from services.gateway.platform import Platform
    rig = Rig()
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True)
    h = hdr(gw, 'p001')
    tid = gw.post('/api/v1/tasks', json={'instruction': 'Add my next assignment to my calendar.'}, headers=h).json()['task_id']
    f = _record(gw, h, tid, rig)
    assert f['task_outcome'] == 'SAFE_FAILURE' and f['verification_result'] == 'NOT_APPLICABLE'
    assert f['whether_plan_was_approved'] is None


def test_real_flow_ut4_stop_before_write(gw):
    from services.gateway.platform import Platform
    rig = Rig()
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True)
    h = hdr(gw, 'p001')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    assert gw.post(f'/api/v1/tasks/{tid}/interrupt', json={'kind': 'STOP'}, headers=h).status_code == 200
    f = _record(gw, h, tid, rig)
    assert f['task_outcome'] == 'STOPPED' and f['verification_result'] == 'NOT_APPLICABLE' and rig.state.events == {}
