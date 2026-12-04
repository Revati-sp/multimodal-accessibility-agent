import csv
import json

import pytest

from experiments.voice.eval import report
from experiments.voice.eval.runner import main as runner_main
from experiments.voice.tests.conftest import clip_line

FILES = ('trials.csv', 'detections.jsonl', 'summary.csv', 'metadata.json', 'tables.md')


@pytest.fixture
def run_dir(make_manifest, tmp_path, capsys, ghost_system):
    path = make_manifest([
        clip_line(clip_id='stop', file='c/stop.wav', command_onset_ms=300, command_offset_ms=600),
        clip_line(clip_id='uh', file='c/uh.wav', category='backchannel', gold_intent='CONVERSATION',
                  transcript='uh-huh', command_onset_ms=None, command_offset_ms=None),
    ], wav_ms=1000)
    assert runner_main(['--manifest', str(path), '--systems', 'ORACLE,ALWAYS_STOP,GHOST', '--mode', 'virtual',
                        '--out', str(tmp_path / 'results'), '--system-arg', 'ORACLE.delay_ms=100']) == 0
    (run,) = (tmp_path / 'results').iterdir()
    capsys.readouterr()
    return run


def test_all_files_written(run_dir):
    assert sorted(p.name for p in run_dir.iterdir()) == sorted(FILES)
    with (run_dir / 'trials.csv').open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 6 and {r['system'] for r in rows} == {'ORACLE', 'ALWAYS_STOP', 'GHOST'}
    assert {r['status'] for r in rows if r['system'] == 'GHOST'} == {'NOT_RUN'}
    detections = [json.loads(line) for line in (run_dir / 'detections.jsonl').read_text().splitlines()]
    oracle_stop = next(d for d in detections if d['system'] == 'ORACLE' and d['clip_id'] == 'stop')
    assert oracle_stop['detections'][0]['emitted_wall_ms'] >= 700 and oracle_stop['detections'][0]['raw'] == 'oracle'


def test_metadata_is_complete(run_dir):
    meta = json.loads((run_dir / 'metadata.json').read_text())
    assert meta['manifest']['sha256'] in run_dir.name or run_dir.name.endswith(meta['manifest']['sha256'][:6])
    assert meta['manifest']['default_timezone_clips'] == 2 and meta['manifest']['public_smoke_test'] is False
    assert meta['settings']['mode'] == 'virtual' and meta['settings']['latency_target_ms'] == 1000
    assert meta['systems']['GHOST']['status'] == 'NOT_RUN' and meta['systems']['ORACLE']['test_double'] is True
    assert meta['systems']['ORACLE']['info']['delay_ms'] == 100
    assert meta['hardware']['summary'] and meta['python'] and 'commit' in meta['git']


def test_tables_label_fakes_and_not_run(run_dir):
    tables = (run_dir / 'tables.md').read_text()
    assert 'Do not edit by hand' in tables and '## T1. Overall' in tables and '## T2.' in tables
    assert '| ORACLE | fake |' in tables and 'not results' in tables
    assert '**NOT_RUN**: GHOST: module not found' in tables
    assert '2/2 = 100%' in tables  # oracle intent accuracy
    assert 'n<20' in tables        # p95 suppressed for small n


def test_tables_come_from_the_csv_files(run_dir):
    before = (run_dir / 'tables.md').read_text()
    assert report.main([str(run_dir)]) == 0
    assert (run_dir / 'tables.md').read_text() == before          # regeneration is identical
    rows = list(csv.DictReader((run_dir / 'summary.csv').open()))
    for row in rows:
        if row['system'] == 'ORACLE' and row['group'] == 'ALL':
            row['intent_k'] = '1'
    with (run_dir / 'summary.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    report.write_tables(run_dir)
    assert '1/2 = 100%' in (run_dir / 'tables.md').read_text()  # proves the table reads the CSV


def test_public_run_is_labelled_smoke_test(make_manifest, tmp_path, capsys):
    path = make_manifest([clip_line(clip_id='sc-stop-1', file='c/sc.wav', source='speech_commands',
                                    category='public_command_word', execution_phase=None, timing='estimated')])
    runner_main(['--manifest', str(path), '--systems', 'ORACLE', '--mode', 'virtual', '--out', str(tmp_path / 'r')])
    (run,) = (tmp_path / 'r').iterdir()
    tables = (run / 'tables.md').read_text()
    assert 'Public-data smoke test' in tables and 'not the official benchmark' in tables
    assert '1 with estimated timing' in tables


def test_refused_run_writes_nothing(make_manifest, tmp_path, capsys):
    path = make_manifest([clip_line(category='date_time', gold_intent='CREATE_TASK', active_task=False,
                                    execution_phase=None, command_onset_ms=None, command_offset_ms=None,
                                    transcript='add it on friday', gold_slots={'date': '2026-12-03'})])
    assert runner_main(['--manifest', str(path), '--systems', 'ORACLE', '--out', str(tmp_path / 'r')]) == 2
    assert 'REFUSED' in capsys.readouterr().err and not (tmp_path / 'r').exists()
