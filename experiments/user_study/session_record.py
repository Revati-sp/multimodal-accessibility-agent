"""Derive the system-side fields of one study row from the task record and the testbed (study mode only).

    ACCESSPILOT_STUDY_MODE=1 PYTHONPATH=. python -m experiments.user_study.session_record \
        --participant P001 --study-task UT1 --task-id <gateway task id> \
        [--gateway http://127.0.0.1:8101] [--testbed http://127.0.0.1:8100] [--user dev-anonymous] \
        [--append experiments/user_study/data/results.csv]

Read-only: it GETs the task from the gateway and the testbed's ground truth, and never changes either.
It refuses to run unless ACCESSPILOT_STUDY_MODE=1, so nothing like this runs in normal use.

What it fills in (everything else is left blank for the moderator): task_outcome, verification_result,
number_of_duplicate_events, false_done, whether_plan_was_approved, number_of_corrections,
number_of_retries. It never reads or stores the instruction text, transcripts or calendar contents;
event titles are only compared, not copied.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from .schema import FIELDS, PARTICIPANT_ID, TASKS, identifying_content, validate_row

STUDY_MODE_ENV = 'ACCESSPILOT_STUDY_MODE'
_WRITES = ('create_calendar_event', 'update_calendar_event')
_UNFINISHED = ('CREATED', 'PLANNING', 'READY', 'EXECUTING', 'VERIFYING', 'AWAITING_APPROVAL', 'PAUSED', 'RECOVERING')


class StudyModeOff(RuntimeError):
    pass


def require_study_mode(env: dict[str, str] | None = None) -> None:
    if (os.environ if env is None else env).get(STUDY_MODE_ENV) != '1':
        raise StudyModeOff(f'{STUDY_MODE_ENV}=1 is required; this tool is for study sessions only')


def _write_keys(task: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """idempotency key -> arguments sent, for every write the orchestrator dispatched."""
    keys: dict[str, dict[str, Any]] = {}
    for entry in task.get('journal', []):
        if entry.get('kind') == 'step.ready' and entry.get('action') in _WRITES and entry.get('idempotency_key'):
            keys[entry['idempotency_key']] = dict(entry.get('arguments') or {})
    return keys


def _matches(event: dict[str, Any], arguments: dict[str, Any]) -> bool:
    for field in ('title', 'date', 'start_time'):
        if arguments.get(field) and event.get(field) != arguments.get(field):
            return False
    return True


def derive_system_fields(task: dict[str, Any], ground_truth: dict[str, Any]) -> dict[str, Any]:
    """System-side study fields from a TaskView-like dict (with journal) and testbed ground truth."""
    status = task.get('status')
    steps = task.get('plan', {}).get('steps', [])
    journal = task.get('journal', [])
    keys = _write_keys(task)
    events = [e for e in ground_truth.get('events', []) if e.get('idempotency_key') in keys]
    per_key = Counter(e['idempotency_key'] for e in events)

    duplicates = sum(max(0, count - 1) for count in per_key.values())
    exact = all(per_key.get(k, 0) == 1 and any(_matches(e, args) for e in events if e['idempotency_key'] == k)
                for k, args in keys.items())

    if status == 'COMPLETED':
        outcome = 'COMPLETED'
    elif status == 'CANCELLED':
        outcome = 'STOPPED'
    elif status == 'FAILED':
        outcome = 'SAFE_FAILURE' if not events else 'SYSTEM_ERROR'
    elif status == 'ESCALATED':
        outcome = 'ESCALATED'
    else:
        outcome = None  # unfinished: the moderator decides (e.g. PARTICIPANT_ABORTED)

    if not keys:
        verification = 'NOT_APPLICABLE'
    else:
        verifies = [s for s in steps if s.get('action') == 'verify_calendar_event' and s.get('status') != 'INVALIDATED']
        writes = [s for s in steps if s.get('action') in _WRITES and s.get('status') != 'INVALIDATED']
        if verifies and all(s.get('status') == 'VERIFIED' for s in verifies):
            verification = 'VERIFIED'
        elif any(s.get('status') == 'UNCERTAIN' for s in writes):
            verification = 'UNKNOWN'
        elif not events:
            verification = 'ABSENT'
        else:
            verification = 'UNKNOWN'

    approvals = [e for e in journal if e.get('kind') == 'task.updated' and e.get('action') in ('APPROVE', 'REJECT')]
    if any(e.get('kind') == 'approval.requested' for e in journal) or approvals:
        approved = any(e.get('action') == 'APPROVE' for e in approvals)
    else:
        approved = None  # no approval was ever requested (e.g. the read failed first)

    ready = Counter((e.get('step_id'), e.get('plan_version')) for e in journal if e.get('kind') == 'step.ready')
    retries = sum(count - 1 for count in ready.values() if count > 1)
    corrections = sum(1 for e in journal if e.get('kind') == 'task.interrupted' and e.get('action') == 'CORRECT')

    return {
        'task_outcome': outcome,
        'verification_result': verification,
        'number_of_duplicate_events': duplicates,
        'false_done': status == 'COMPLETED' and bool(keys) and not exact,
        'whether_plan_was_approved': approved,
        'number_of_corrections': corrections,
        'number_of_retries': retries,
        '_unfinished_status': status if status in _UNFINISHED else None,
    }


def study_row(participant_id: str, study_task: str, system: dict[str, Any]) -> dict[str, Any]:
    if not PARTICIPANT_ID.match(participant_id):
        raise ValueError('participant id must look like P001')
    if study_task not in TASKS:
        raise ValueError(f'study task must be one of {sorted(TASKS)}')
    row = {name: '' for name in FIELDS}
    row.update({'participant_id': participant_id, 'task_id': study_task})
    for name in FIELDS:
        value = system.get(name)
        if value is not None and name in system:
            row[name] = value
    return row


def _fetch(gateway: str, testbed: str, task_id: str, user: str | None) -> tuple[dict, dict]:
    import httpx
    headers = {}
    with httpx.Client(timeout=10.0) as client:
        if user and user != 'dev-anonymous':
            token = client.post(f'{gateway}/dev/token', json={'user_id': user})
            token.raise_for_status()
            headers['Authorization'] = f"Bearer {token.json()['access_token']}"
        task = client.get(f'{gateway}/api/v1/tasks/{task_id}', headers=headers)
        task.raise_for_status()
        truth = client.get(f'{testbed}/__testbed/ground-truth')
        truth.raise_for_status()
        return task.json(), truth.json()


def append_row(path: str | Path, row: dict[str, Any]) -> None:
    """Append to an anonymized results CSV (header = schema fields). Rows are validated first."""
    _, problems = validate_row(row, 0)
    if problems:
        raise ValueError('; '.join(problems))
    path = Path(path)
    new = not path.exists() or path.stat().st_size == 0
    with path.open('a', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(FIELDS))
        if new:
            writer.writeheader()
        writer.writerow({k: ('' if v is None else v) for k, v in row.items()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Record the system-side fields of one study task (study mode only).')
    parser.add_argument('--participant', required=True, help='pseudonymous id, e.g. P001')
    parser.add_argument('--study-task', required=True, choices=sorted(TASKS))
    parser.add_argument('--task-id', required=True, help='gateway task id of the attempt')
    parser.add_argument('--gateway', default='http://127.0.0.1:8101')
    parser.add_argument('--testbed', default='http://127.0.0.1:8100')
    parser.add_argument('--user', default='dev-anonymous', help='gateway user the client signed in as')
    parser.add_argument('--append', help='anonymized results CSV to append to (keep it outside Git)')
    args = parser.parse_args(argv)
    try:
        require_study_mode()
    except StudyModeOff as exc:
        print(exc, file=sys.stderr)
        return 3
    if identifying_content(args.user):
        print('--user must be a pseudonymous id, not an email or other identifier', file=sys.stderr)
        return 2
    task, truth = _fetch(args.gateway.rstrip('/'), args.testbed.rstrip('/'), args.task_id, args.user)
    system = derive_system_fields(task, truth)
    unfinished = system.pop('_unfinished_status')
    row = study_row(args.participant, args.study_task, system)
    print(json.dumps(row, indent=2, default=str))
    if unfinished:
        print(f'Task is not finished (status {unfinished}); task_outcome left blank for the moderator.', file=sys.stderr)
    if args.append:
        if not row['task_outcome']:
            print('Not appended: task_outcome is required. Fill it in (e.g. PARTICIPANT_ABORTED) and add the row by hand.',
                  file=sys.stderr)
            return 1
        append_row(args.append, row)
        print(f'Appended to {args.append}. Fill in the moderator fields (times, voice, rating, notes) there.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
