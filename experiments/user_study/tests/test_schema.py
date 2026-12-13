"""Results schema validation and anonymization checks.

All rows here are SYNTHETIC TEST FIXTURES for the validator. They are not study data and no participant exists.
"""
import json

import pytest

from experiments.user_study.schema import (FIELDS, OUTCOMES, TASKS, SchemaError, identifying_content, load_results,
                                           validate_rows)


def fixture_row(**overrides):
    row = {
        'participant_id': 'P001', 'task_id': 'UT1',
        'task_start_time': '2027-02-01T10:00:00-08:00', 'task_end_time': '2027-02-01T10:01:30-08:00',
        'completion_time_seconds': '90', 'task_outcome': 'COMPLETED',
        'whether_voice_was_used': 'yes', 'whether_transcript_was_corrected': 'no', 'whether_plan_was_approved': 'yes',
        'number_of_corrections': '0', 'number_of_retries': '0', 'number_of_duplicate_events': '0',
        'false_done': 'no', 'verification_result': 'VERIFIED', 'participant_help_requested': 'no',
        'moderator_notes_without_identifying_information': 'used keyboard for approval', 'post_task_rating': '6',
    }
    row.update(overrides)
    return row


def problems(rows):
    with pytest.raises(SchemaError) as caught:
        validate_rows(rows)
    return caught.value.problems


def test_valid_row_is_parsed_with_types():
    (row,) = validate_rows([fixture_row()])
    assert row['participant_id'] == 'P001' and row['task_outcome'] == 'COMPLETED'
    assert row['whether_voice_was_used'] is True and row['false_done'] is False
    assert row['number_of_duplicate_events'] == 0 and row['completion_time_seconds'] == 90.0
    assert row['post_task_rating'] == 6


def test_schema_has_exactly_the_documented_fields_and_values():
    assert len(FIELDS) == 17 and FIELDS[0] == 'participant_id'
    assert OUTCOMES == ('COMPLETED', 'SAFE_FAILURE', 'STOPPED', 'ESCALATED', 'PARTICIPANT_ABORTED', 'SYSTEM_ERROR')
    assert sorted(TASKS) == ['UT1', 'UT2', 'UT3', 'UT4', 'UT5', 'UT6', 'UT7']


@pytest.mark.parametrize('pid', ['p001', 'P01', 'P0001', 'Alice', 'P00A', '001', 'P001 ', 'student-17'])
def test_invalid_participant_ids_are_rejected(pid):
    rows = [fixture_row(participant_id=pid)]
    if pid == 'P001 ':
        assert validate_rows(rows)[0]['participant_id'] == 'P001'   # surrounding spaces are trimmed
        return
    assert any('participant_id' in p for p in problems(rows))


@pytest.mark.parametrize('field', ['participant_id', 'task_id', 'task_outcome'])
def test_missing_required_fields_are_rejected(field):
    assert any(f'required field {field}' in p for p in problems([fixture_row(**{field: ''})]))


def test_optional_fields_may_be_missing_and_stay_missing():
    optional = {f: '' for f in FIELDS if f not in ('participant_id', 'task_id', 'task_outcome')}
    (row,) = validate_rows([fixture_row(**optional)])
    assert all(row[f] is None for f in optional)


@pytest.mark.parametrize('outcome', ['DONE', 'completed', 'SUCCESS', 'FAILED'])
def test_outcomes_outside_the_controlled_list_are_rejected(outcome):
    assert any('task_outcome' in p for p in problems([fixture_row(task_outcome=outcome)]))


@pytest.mark.parametrize('field,value', [
    ('task_id', 'UT9'), ('verification_result', 'OK'), ('whether_voice_was_used', 'maybe'),
    ('number_of_retries', '-1'), ('number_of_duplicate_events', '1.5'), ('post_task_rating', '8'),
    ('post_task_rating', '0'), ('completion_time_seconds', '-3'), ('task_start_time', 'yesterday'),
])
def test_bad_values_are_rejected(field, value):
    assert any(field in p for p in problems([fixture_row(**{field: value})]))


def test_inconsistent_times_are_rejected():
    assert any('before' in p for p in problems([fixture_row(task_end_time='2027-02-01T09:59:00-08:00',
                                                             completion_time_seconds='')]))
    assert any('disagrees' in p for p in problems([fixture_row(completion_time_seconds='30')]))


def test_unknown_columns_are_rejected():
    for column in ('name', 'email', 'transcript', 'audio_file', 'calendar_id'):
        assert any('unknown column' in p for p in problems([{**fixture_row(), column: 'x'}]))


@pytest.mark.parametrize('note,kind', [
    ('contact jane.doe@example.edu later', 'email address'),
    ('event in abc123@group.calendar.google.com', 'Google calendar id'),
    ('call 408 555 0199 for follow-up', 'phone number'),
    ('see https://drive.example.com/x', 'URL'),
    ('token ya29.a0AfH6SMB', 'token-like string'),
    ('idempotency 363669f99100044e7356f9ffa1b2cb02774e24ef76f91454acc169a6b4ee880c', 'token-like string'),
    ('student 012345678 said', 'student id'),
])
def test_identifying_notes_are_rejected(note, kind):
    assert kind in identifying_content(note)
    assert any('identifying' in p for p in problems([fixture_row(moderator_notes_without_identifying_information=note)]))


def test_plain_notes_pass_the_identifying_check():
    assert identifying_content('asked what happened after approval; found the Stop control quickly') == []


def test_duplicate_participant_task_rows_are_rejected():
    assert any('duplicate row' in p for p in problems([fixture_row(), fixture_row()]))


def test_csv_with_extra_column_is_rejected(tmp_path):
    path = tmp_path / 'results.csv'
    path.write_text(','.join(FIELDS) + ',name\n', encoding='utf-8')
    with pytest.raises(SchemaError, match='unknown column'):
        load_results(path)


def test_csv_header_only_template_loads_as_empty(tmp_path):
    path = tmp_path / 'results.csv'
    path.write_text(','.join(FIELDS) + '\n', encoding='utf-8')
    assert load_results(path) == []


def test_committed_template_has_header_only():
    from pathlib import Path
    template = Path(__file__).resolve().parents[1] / 'results_template.csv'
    lines = template.read_text(encoding='utf-8').splitlines()
    assert lines == [','.join(FIELDS)]                       # no participant rows are committed


def test_json_must_be_a_list(tmp_path):
    path = tmp_path / 'results.json'
    path.write_text(json.dumps({'participant_id': 'P001'}), encoding='utf-8')
    with pytest.raises(SchemaError, match='list'):
        load_results(path)
    path.write_text(json.dumps([fixture_row()]), encoding='utf-8')
    assert len(load_results(path)) == 1


def test_unsupported_file_type(tmp_path):
    path = tmp_path / 'results.xlsx'
    path.write_text('x', encoding='utf-8')
    with pytest.raises(SchemaError, match='unsupported'):
        load_results(path)
