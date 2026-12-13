"""Anonymized results schema for the AccessPilot target-user study (Evaluation and Research Layer).

One row = one participant attempting one study task. Documented in docs/user-study/results-schema.md.

Validation is strict on purpose:
  * only the columns below are accepted (an extra column such as ``name`` or ``transcript`` is an error);
  * participant ids must look like ``P001``;
  * moderator notes are scanned for emails, phone numbers, Google calendar ids, URLs and token-like strings;
  * empty cells become ``None`` (missing) and are never filled in.
Nothing here invents a value: a field that was not recorded stays missing.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

FIELDS = (
    'participant_id',
    'task_id',
    'task_start_time',
    'task_end_time',
    'completion_time_seconds',
    'task_outcome',
    'whether_voice_was_used',
    'whether_transcript_was_corrected',
    'whether_plan_was_approved',
    'number_of_corrections',
    'number_of_retries',
    'number_of_duplicate_events',
    'false_done',
    'verification_result',
    'participant_help_requested',
    'moderator_notes_without_identifying_information',
    'post_task_rating',
)
REQUIRED = ('participant_id', 'task_id', 'task_outcome')

OUTCOMES = ('COMPLETED', 'SAFE_FAILURE', 'STOPPED', 'ESCALATED', 'PARTICIPANT_ABORTED', 'SYSTEM_ERROR')
VERIFICATION_RESULTS = ('VERIFIED', 'ABSENT', 'UNKNOWN', 'NOT_APPLICABLE')

# Study tasks and the outcome that counts as success for each (docs/user-study/protocol.md, section 7).
TASKS: dict[str, dict[str, str]] = {
    'UT1': {'name': 'successful task', 'expected_outcome': 'COMPLETED'},
    'UT2': {'name': 'correction', 'expected_outcome': 'COMPLETED'},
    'UT3': {'name': 'pause and resume', 'expected_outcome': 'COMPLETED'},
    'UT4': {'name': 'stop before the write', 'expected_outcome': 'STOPPED'},
    'UT5': {'name': 'ambiguous request', 'expected_outcome': 'SAFE_FAILURE'},
    'UT6': {'name': 'timeout after save (no duplicate)', 'expected_outcome': 'COMPLETED'},
    'UT7': {'name': 'status question', 'expected_outcome': 'COMPLETED'},
}

RATING_MIN, RATING_MAX = 1, 7          # Single Ease Question (SEQ): 1 very difficult .. 7 very easy

PARTICIPANT_ID = re.compile(r'^P\d{3}$')
_BOOL_TRUE = {'true', 'yes', 'y', '1'}
_BOOL_FALSE = {'false', 'no', 'n', '0'}
_INT_FIELDS = ('number_of_corrections', 'number_of_retries', 'number_of_duplicate_events')
_BOOL_FIELDS = ('whether_voice_was_used', 'whether_transcript_was_corrected', 'whether_plan_was_approved',
                'false_done', 'participant_help_requested')
_TIME_FIELDS = ('task_start_time', 'task_end_time')

# Patterns that must never appear in notes. Names cannot be detected reliably: the moderator guide forbids them.
_IDENTIFYING = {
    'email address': re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+'),
    'Google calendar id': re.compile(r'calendar\.google\.com|group\.calendar', re.I),
    'phone number': re.compile(r'(?<!\d)(?:\+?\d[\s().-]?){9,}\d(?!\d)'),
    'URL': re.compile(r'https?://|www\.', re.I),
    'token-like string': re.compile(r'\bya29\.|\bAIza[0-9A-Za-z_-]{10,}|\b[0-9a-f]{32,}\b|\bv1\.[\w-]{10,}\.', re.I),
    'student id': re.compile(r'\b0\d{8}\b'),
}


class SchemaError(ValueError):
    """The data does not satisfy the results schema. ``problems`` lists every issue found."""

    def __init__(self, problems: list[str]):
        super().__init__('; '.join(problems[:10]) + (f' (+{len(problems) - 10} more)' if len(problems) > 10 else ''))
        self.problems = problems


@dataclass
class Row:
    values: dict[str, Any] = field(default_factory=dict)

    def __getitem__(self, key: str) -> Any:
        return self.values.get(key)


def identifying_content(text: str | None) -> list[str]:
    """Kinds of identifying information found in free text (empty list = none found)."""
    if not text:
        return []
    return [kind for kind, pattern in _IDENTIFYING.items() if pattern.search(text)]


def _missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == '')


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _BOOL_TRUE:
        return True
    if text in _BOOL_FALSE:
        return False
    raise ValueError(f'not a boolean: {value!r}')


def _parse_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError('boolean given for a count')
    number = int(str(value).strip()) if not isinstance(value, int) else value
    if number < 0:
        raise ValueError('negative count')
    return number


def _parse_float(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError('boolean given for a number')
    number = float(value)
    if number != number or number < 0:  # NaN or negative
        raise ValueError('invalid duration')
    return number


def _parse_time(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))


def validate_row(raw: dict[str, Any], index: int) -> tuple[Row, list[str]]:
    """Parse one raw row. Returns the parsed row and a list of problems (empty = valid)."""
    where = f'row {index}'
    problems: list[str] = []
    unknown = sorted(set(raw) - set(FIELDS))
    if unknown:
        problems.append(f'{where}: unknown column(s) {unknown}; only schema fields are allowed')
    values: dict[str, Any] = {}
    for name in FIELDS:
        value = raw.get(name)
        if _missing(value):
            values[name] = None
            if name in REQUIRED:
                problems.append(f'{where}: required field {name} is missing')
            continue
        try:
            if name == 'participant_id':
                pid = str(value).strip()
                if not PARTICIPANT_ID.match(pid):
                    raise ValueError('participant_id must look like P001')
                values[name] = pid
            elif name == 'task_id':
                tid = str(value).strip()
                if tid not in TASKS:
                    raise ValueError(f'unknown task_id; expected one of {sorted(TASKS)}')
                values[name] = tid
            elif name == 'task_outcome':
                outcome = str(value).strip()
                if outcome not in OUTCOMES:
                    raise ValueError(f'unknown outcome; expected one of {list(OUTCOMES)}')
                values[name] = outcome
            elif name == 'verification_result':
                result = str(value).strip()
                if result not in VERIFICATION_RESULTS:
                    raise ValueError(f'unknown verification_result; expected one of {list(VERIFICATION_RESULTS)}')
                values[name] = result
            elif name in _BOOL_FIELDS:
                values[name] = _parse_bool(value)
            elif name in _INT_FIELDS:
                values[name] = _parse_int(value)
            elif name == 'completion_time_seconds':
                values[name] = _parse_float(value)
            elif name == 'post_task_rating':
                rating = _parse_int(value)
                if not RATING_MIN <= rating <= RATING_MAX:
                    raise ValueError(f'rating must be {RATING_MIN}..{RATING_MAX}')
                values[name] = rating
            elif name in _TIME_FIELDS:
                values[name] = _parse_time(value)
            elif name == 'moderator_notes_without_identifying_information':
                note = str(value).strip()
                found = identifying_content(note)
                if found:
                    raise ValueError(f'notes contain possible identifying information ({", ".join(found)})')
                values[name] = note
        except (TypeError, ValueError) as exc:
            problems.append(f'{where}: {name}: {exc}')
            values[name] = None
    start, end = values.get('task_start_time'), values.get('task_end_time')
    if start is not None and end is not None:
        if (start.tzinfo is None) != (end.tzinfo is None):
            problems.append(f'{where}: task_start_time and task_end_time must both have, or both lack, a UTC offset')
        elif end < start:
            problems.append(f'{where}: task_end_time is before task_start_time')
        elif values.get('completion_time_seconds') is not None:
            span = (end - start).total_seconds()
            if abs(span - values['completion_time_seconds']) > 1.0:
                problems.append(f'{where}: completion_time_seconds disagrees with start/end times by more than 1 s')
    return Row(values), problems


def validate_rows(rows: Iterable[dict[str, Any]]) -> list[Row]:
    """Validate every row; raise SchemaError listing all problems, including duplicate (participant, task) pairs."""
    parsed: list[Row] = []
    problems: list[str] = []
    seen: dict[tuple[str, str], int] = {}
    for index, raw in enumerate(rows, start=1):
        if not isinstance(raw, dict):
            problems.append(f'row {index}: not an object')
            continue
        row, row_problems = validate_row(raw, index)
        problems.extend(row_problems)
        pair = (row['participant_id'], row['task_id'])
        if None not in pair:
            if pair in seen:
                problems.append(f'row {index}: duplicate row for {pair[0]} {pair[1]} (first at row {seen[pair]})')
            else:
                seen[pair] = index
        parsed.append(row)
    if problems:
        raise SchemaError(problems)
    return parsed


def load_results(path: str | Path) -> list[Row]:
    """Load and validate a CSV (header = schema fields) or JSON (list of objects) results file."""
    path = Path(path)
    if path.suffix.lower() == '.json':
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, list):
            raise SchemaError(['JSON results must be a list of row objects'])
        return validate_rows(data)
    if path.suffix.lower() == '.csv':
        with path.open(newline='', encoding='utf-8') as handle:
            reader = csv.DictReader(handle)
            header = reader.fieldnames or []
            unknown = sorted(set(header) - set(FIELDS))
            if unknown:
                raise SchemaError([f'unknown column(s) {unknown}; only schema fields are allowed'])
            missing = [f for f in REQUIRED if f not in header]
            if missing:
                raise SchemaError([f'missing required column(s) {missing}'])
            return validate_rows(list(reader))
    raise SchemaError([f'unsupported file type {path.suffix!r}; use .csv or .json'])
