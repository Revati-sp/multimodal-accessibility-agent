"""Metric calculations of the analysis script.

All rows here are SYNTHETIC TEST FIXTURES with hand-computed expected values. They are not study data.
"""
import csv

import pytest

from experiments.user_study.analyze import NO_DATA, compute_metrics, main, write_outputs
from experiments.user_study.schema import FIELDS, validate_rows


def r(pid, task, outcome, **kw):
    base = {'participant_id': pid, 'task_id': task, 'task_outcome': outcome}
    base.update({k: str(v) for k, v in kw.items()})
    return base


FIXTURE = [   # 2 fictional fixture ids, 6 attempts
    r('P001', 'UT1', 'COMPLETED', completion_time_seconds=60, false_done='no', number_of_duplicate_events=0,
      whether_plan_was_approved='yes', whether_voice_was_used='yes', whether_transcript_was_corrected='yes',
      post_task_rating=6, number_of_corrections=0),
    r('P001', 'UT2', 'COMPLETED', completion_time_seconds=120, false_done='no', number_of_duplicate_events=0,
      whether_plan_was_approved='yes', whether_voice_was_used='yes', whether_transcript_was_corrected='no',
      post_task_rating=5, number_of_corrections=1),
    r('P001', 'UT5', 'SAFE_FAILURE', completion_time_seconds=30, false_done='no', number_of_duplicate_events=0,
      whether_voice_was_used='no', post_task_rating=4),
    r('P002', 'UT1', 'COMPLETED', completion_time_seconds=90, false_done='yes', number_of_duplicate_events=1,
      whether_plan_was_approved='yes', whether_voice_was_used='yes', post_task_rating=3),
    r('P002', 'UT2', 'PARTICIPANT_ABORTED', number_of_corrections=2, whether_plan_was_approved='no'),
    r('P002', 'UT4', 'STOPPED', completion_time_seconds=45, false_done='no', number_of_duplicate_events=0,
      whether_plan_was_approved='no', post_task_rating=7),
]


def metrics(rows):
    return {m.name: m for m in compute_metrics(validate_rows(rows))}


def test_rates_and_averages_match_hand_computation():
    m = metrics(FIXTURE)
    assert m['task_completion_rate'].value == pytest.approx(3 / 6)
    assert m['task_success_rate'].value == pytest.approx(5 / 6)          # UT1, UT2, UT5, UT1, UT4 met; P002 UT2 did not
    assert m['safe_failure_rate'].value == pytest.approx(1 / 6)
    assert m['false_completion_rate'].value == pytest.approx(1 / 5)      # one row did not record false_done
    assert m['false_completion_rate'].n_missing == 1
    assert m['duplicate_event_rate'].value == pytest.approx(1 / 5)
    assert m['total_duplicate_events'].value == 1
    assert m['mean_completion_time_seconds'].value == pytest.approx((60 + 120 + 30 + 90 + 45) / 5)
    assert m['median_completion_time_seconds'].value == 60
    assert m['correction_success_rate'].value == pytest.approx(1 / 2)    # both UT2 rows; one completed
    assert m['approval_rate'].value == pytest.approx(3 / 5)
    assert m['voice_transcript_correction_rate'].value == pytest.approx(1 / 2)   # P002 UT1 did not record it
    assert m['voice_transcript_correction_rate'].n_missing == 1
    assert m['mean_post_task_rating'].value == pytest.approx((6 + 5 + 4 + 3 + 7) / 5)


def test_duplicate_and_false_done_are_counted_per_attempt():
    rows = [r('P001', 'UT6', 'COMPLETED', number_of_duplicate_events=2, false_done='yes'),
            r('P002', 'UT6', 'COMPLETED', number_of_duplicate_events=0, false_done='no'),
            r('P003', 'UT6', 'COMPLETED', number_of_duplicate_events=0, false_done='no')]
    m = metrics(rows)
    assert m['duplicate_event_rate'].value == pytest.approx(1 / 3)
    assert m['total_duplicate_events'].value == 2
    assert m['false_completion_rate'].value == pytest.approx(1 / 3)


def test_missing_values_are_excluded_never_filled():
    m = metrics([r('P001', 'UT1', 'COMPLETED'), r('P002', 'UT1', 'COMPLETED', completion_time_seconds=40)])
    assert m['mean_completion_time_seconds'].value == 40 and m['mean_completion_time_seconds'].n_missing == 1
    assert m['false_completion_rate'].value is None and m['false_completion_rate'].n_missing == 2
    assert m['mean_post_task_rating'].value is None


def test_empty_dataset_reports_no_data(tmp_path):
    m = metrics([])
    assert all(metric.value is None for metric in m.values())
    paths = write_outputs([], tmp_path)
    text = paths['summary_md'].read_text()
    assert 'No participant data exists' in text and '%' not in text
    with paths['summary_csv'].open() as handle:
        assert {row['value'] for row in csv.DictReader(handle)} == {NO_DATA}


def test_outputs_contain_no_notes_or_participant_rows(tmp_path):
    rows = validate_rows([r('P001', 'UT1', 'COMPLETED', moderator_notes_without_identifying_information='paused twice')])
    paths = write_outputs(rows, tmp_path)
    for path in paths.values():
        text = path.read_text()
        assert 'paused twice' not in text and 'P001' not in text


def test_by_task_lists_every_task(tmp_path):
    paths = write_outputs(validate_rows(FIXTURE), tmp_path)
    with paths['by_task_csv'].open() as handle:
        tasks = list(csv.DictReader(handle))
    assert [t['task_id'] for t in tasks] == ['UT1', 'UT2', 'UT3', 'UT4', 'UT5', 'UT6', 'UT7']
    ut1 = tasks[0]
    assert ut1['attempts'] == '2' and ut1['task_success_rate'] == '100.0%' and ut1['false_completion_rate'] == '50.0%'
    assert tasks[2]['attempts'] == '0' and tasks[2]['task_success_rate'] == NO_DATA


def test_cli_rejects_invalid_data(tmp_path, capsys):
    path = tmp_path / 'results.csv'
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(FIELDS))
        writer.writeheader()
        writer.writerow({'participant_id': 'Alice', 'task_id': 'UT1', 'task_outcome': 'COMPLETED'})
    assert main([str(path), '--out', str(tmp_path / 'out')]) == 2
    assert 'participant_id' in capsys.readouterr().err
    assert not (tmp_path / 'out').exists()


def test_cli_on_header_only_file_says_no_data(tmp_path, capsys):
    path = tmp_path / 'results.csv'
    path.write_text(','.join(FIELDS) + '\n')
    assert main([str(path), '--out', str(tmp_path / 'out')]) == 0
    assert 'No participant data exists' in capsys.readouterr().out
