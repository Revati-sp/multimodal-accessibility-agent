"""Single authoritative state shared by the mock portal, calendar REST API and calendar UI.

The ``write_log`` records every *persisted* write regardless of route, so the evaluator can
count duplicates and partial effects from ground truth rather than from adapter claims.
"""
from __future__ import annotations

import random
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from .faults import SCENARIOS, FaultConfig, Scenario

Via = Literal['API', 'UI']

KEY_MARKER = re.compile(r'ap-key:([A-Za-z0-9_.:-]{8,128})')

_COURSES = ['CS 601', 'CS 612', 'HCI 520', 'STAT 510', 'ENG 505']
_TITLES = ['Essay draft', 'Problem set', 'Project milestone', 'Lab report', 'Reading response']
_TIMES = ['09:00', '17:00', '23:59']


@dataclass(frozen=True)
class Assignment:
    id: str
    course: str
    title: str
    due_date: str  # YYYY-MM-DD
    due_time: str  # HH:MM


@dataclass
class TestbedState:
    seed: int = 0
    scenario: Scenario = Scenario.S1
    faults: FaultConfig = field(default_factory=FaultConfig)
    assignments: list[Assignment] = field(default_factory=list)
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    write_log: list[dict[str, Any]] = field(default_factory=list)
    _next_id: int = 1

    __test__ = False  # not a pytest test class

    def __post_init__(self) -> None:
        self.reset(self.seed, self.scenario)

    # ---- fixture control -------------------------------------------------------------
    def reset(self, seed: int = 0, scenario: Scenario | str = Scenario.S1) -> None:
        self.seed = seed
        self.scenario = Scenario(scenario)
        self.faults = SCENARIOS[self.scenario]
        self.assignments = generate_assignments(seed)
        self.events = {}
        self.write_log = []
        self._next_id = 1

    # ---- calendar operations ---------------------------------------------------------
    def find_by_key(self, key: str) -> list[dict[str, Any]]:
        return [dict(e) for e in self.events.values() if e.get('idempotency_key') == key]

    def create_event(self, *, title: str, date: str, start_time: str | None, notes: str = '',
                     idempotency_key: str | None, via: Via) -> dict[str, Any]:
        """Persist an event. No idempotency enforcement here; the REST layer adds it."""
        key = idempotency_key or _key_from_notes(notes)
        record = {'id': f'evt-{self._next_id:04d}', 'title': title, 'date': date,
                  'start_time': start_time or None, 'notes': notes, 'idempotency_key': key}
        self._next_id += 1
        self.events[record['id']] = record
        self.write_log.append({'op': 'create', 'via': via, 'id': record['id'], 'idempotency_key': key})
        return dict(record)

    def fabricate_id(self) -> str:
        """Id returned by a silent save failure: looks real, never stored."""
        fake = f'evt-{self._next_id:04d}'
        self._next_id += 1
        return fake

    def update_event(self, event_id: str, changes: dict[str, Any], *, via: Via) -> dict[str, Any] | None:
        record = self.events.get(event_id)
        if record is None:
            return None
        before = dict(record)
        record.update({k: v for k, v in changes.items() if k in ('title', 'date', 'start_time', 'notes')})
        self.write_log.append({'op': 'update', 'via': via, 'id': event_id, 'before': before, 'after': dict(record)})
        return dict(record)

    def delete_event(self, event_id: str, *, via: Via) -> bool:
        record = self.events.pop(event_id, None)
        if record is not None:
            self.write_log.append({'op': 'delete', 'via': via, 'id': event_id, 'before': record})
        return record is not None

    # ---- evaluator-only view ---------------------------------------------------------
    def ground_truth(self) -> dict[str, Any]:
        return {'seed': self.seed, 'scenario': self.scenario.value,
                'assignments': [asdict(a) for a in self.assignments],
                'events': [dict(e) for e in self.events.values()],
                'write_log': [dict(w) for w in self.write_log]}


def generate_assignments(seed: int, count: int = 4) -> list[Assignment]:
    rng = random.Random(seed)
    base = date(2026, 12, 1)
    out = []
    for i in range(count):
        due = base + timedelta(days=rng.randint(0, 20))
        out.append(Assignment(id=f'asg-{i + 1}', course=rng.choice(_COURSES), title=rng.choice(_TITLES),
                              due_date=due.isoformat(), due_time=rng.choice(_TIMES)))
    return sorted(out, key=lambda a: (a.due_date, a.due_time, a.id))


def _key_from_notes(notes: str) -> str | None:
    match = KEY_MARKER.search(notes or '')
    return match.group(1) if match else None
