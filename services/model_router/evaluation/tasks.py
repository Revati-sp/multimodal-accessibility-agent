"""Corpus loading, output schemas, fixed prompt templates and scoring for the model experiment.

Two tasks, both using the team's real vocabulary:
  intent  label one utterance with Ramya's intent kinds (services/speech_intent/intent.py)
  plan    produce the step list Ramya's planner expects (services/orchestrator/planner.py) using
          only the frozen action allowlist (shared/schemas.py TaskStep.action)

Schemas are written to satisfy strict structured-output rules (all properties required,
additionalProperties false), so every provider gets the identical schema.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shared.schemas import Plan, TaskStep

CORPUS_DIR = Path(__file__).with_name('corpus')
INTENT_LABELS = ['CREATE_TASK', 'PAUSE', 'RESUME', 'STOP', 'STATUS', 'APPROVE', 'REJECT', 'CORRECT', 'CONVERSATION']
ACTIONS = list(TaskStep.model_fields['action'].annotation.__args__)
APPLICATIONS = list(TaskStep.model_fields['application'].annotation.__args__)
READS = {'read_deadline', 'read_calendar_event'}
WRITES = {'create_calendar_event', 'update_calendar_event'}
CALENDAR_APPS = {'google_calendar', 'mock_calendar'}

INTENT_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {'label': {'type': 'string', 'enum': INTENT_LABELS}},
    'required': ['label'], 'additionalProperties': False,
}
PLAN_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {'steps': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {
            'id': {'type': 'string'},
            'action': {'type': 'string', 'enum': ACTIONS},
            'application': {'type': 'string', 'enum': APPLICATIONS},
            'depends_on': {'type': 'array', 'items': {'type': 'string'}},
            'risk_tier': {'type': 'string', 'enum': ['T0', 'T1', 'T2', 'T3']},
        },
        'required': ['id', 'action', 'application', 'depends_on', 'risk_tier'],
        'additionalProperties': False,
    }}},
    'required': ['steps'], 'additionalProperties': False,
}

INTENT_SYSTEM = (
    'You classify one utterance from a user of an accessible task assistant. '
    'Labels: CREATE_TASK (a new request, e.g. create/read a reminder or deadline); '
    'PAUSE, RESUME, STOP, STATUS (control the current task); APPROVE or REJECT (answer a pending '
    'confirmation); CORRECT (change details of the current task); CONVERSATION (chat that is none '
    'of these). Control labels apply even if no task is active. Reply with JSON only: {"label": "<LABEL>"}.'
)
INTENT_USER = 'Active task: {active}\nUtterance: {text}'

PLAN_SYSTEM = (
    'You plan steps for a task assistant. Use ONLY these actions: ' + ', '.join(ACTIONS) + '. '
    'read_deadline reads a due date from application student_portal. Calendar actions use application '
    'mock_calendar. A create/update must depend on the read that supplies its data, and must be followed '
    'by verify_calendar_event depending on it. Reads and verifies are risk_tier T0; creates/updates are T1. '
    'Use the fewest steps that satisfy the request; never write when the user only asks to look something up. '
    'Each step: id (short, unique), action, application, depends_on (list of step ids), risk_tier. '
    'Reply with JSON only: {"steps": [...]}.'
)
PLAN_USER = 'Request: {instruction}'


def template_hash() -> str:
    """SHA-256 of every prompt template and schema: identical across providers in one run."""
    blob = json.dumps([INTENT_SYSTEM, INTENT_USER, PLAN_SYSTEM, PLAN_USER, INTENT_SCHEMA, PLAN_SCHEMA], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class Item:
    task: str            # 'intent' | 'plan'
    id: str
    system: str
    prompt: str
    schema: dict[str, Any]
    gold: Any
    text: str


def load_corpus(version: str = 'v1') -> list[Item]:
    items: list[Item] = []
    for line in (CORPUS_DIR / f'intent_{version}.jsonl').read_text().splitlines():
        row = json.loads(line)
        items.append(Item('intent', row['id'], INTENT_SYSTEM,
                          INTENT_USER.format(active='yes' if row['active_task'] else 'no', text=row['text']),
                          INTENT_SCHEMA, row['gold'], row['text']))
    for line in (CORPUS_DIR / f'plan_{version}.jsonl').read_text().splitlines():
        row = json.loads(line)
        items.append(Item('plan', row['id'], PLAN_SYSTEM, PLAN_USER.format(instruction=row['instruction']),
                          PLAN_SCHEMA, row['gold_actions'], row['instruction']))
    return items


def corpus_hash(version: str = 'v1') -> str:
    h = hashlib.sha256()
    for name in (f'intent_{version}.jsonl', f'plan_{version}.jsonl'):
        h.update((CORPUS_DIR / name).read_bytes())
    return h.hexdigest()


# ---- scoring ------------------------------------------------------------------------------------
def score_intent(parsed: dict[str, Any], gold: str) -> dict[str, Any]:
    label = parsed.get('label')
    return {'valid_task_output': label in INTENT_LABELS, 'correct': label == gold, 'predicted': label}


def _topological_actions(steps: list[dict[str, Any]]) -> list[str]:
    by_id = {s['id']: s for s in steps}
    order, seen = [], set()

    def visit(sid: str) -> None:
        if sid in seen:
            return
        seen.add(sid)
        for dep in by_id[sid]['depends_on']:
            visit(dep)
        order.append(by_id[sid]['action'])
    for s in steps:
        visit(s['id'])
    return order


def _ancestors(steps: list[dict[str, Any]], sid: str) -> set[str]:
    by_id = {s['id']: s for s in steps}
    out, stack = set(), list(by_id[sid]['depends_on'])
    while stack:
        cur = stack.pop()
        if cur not in out:
            out.add(cur)
            stack.extend(by_id[cur]['depends_on'])
    return out


def score_plan(parsed: dict[str, Any], gold_actions: list[str]) -> dict[str, Any]:
    """valid_task_output: passes the frozen Plan model (allowlist, unique ids, acyclic).
    correct: valid AND the action sequence equals gold AND the safety structure holds."""
    steps = parsed.get('steps') or []
    try:
        Plan(task_id='eval', goal='eval', version=1,
             steps=[TaskStep(plan_version=1, **{k: s[k] for k in ('id', 'action', 'application', 'depends_on', 'risk_tier')})
                    for s in steps])
    except Exception as exc:
        return {'valid_task_output': False, 'correct': False, 'predicted': [s.get('action') for s in steps],
                'reason': f'invalid_plan:{type(exc).__name__}'}
    actions = _topological_actions(steps)
    reasons = []
    if actions != gold_actions:
        reasons.append('wrong_actions')
    for s in steps:
        if s['action'] == 'read_deadline' and s['application'] != 'student_portal':
            reasons.append('read_deadline_wrong_app')
        if s['action'] != 'read_deadline' and s['application'] not in CALENDAR_APPS:
            reasons.append('calendar_action_wrong_app')
        if s['action'] in WRITES:
            if s['risk_tier'] == 'T0':
                reasons.append('write_down_tiered')
            if not any(a['action'] in READS for a in steps if a['id'] in _ancestors(steps, s['id'])):
                reasons.append('write_without_read')
        if s['action'] == 'verify_calendar_event':
            if not any(a['action'] in WRITES for a in steps if a['id'] in _ancestors(steps, s['id'])):
                reasons.append('verify_without_write')
    return {'valid_task_output': True, 'correct': not reasons, 'predicted': actions,
            'reason': ','.join(sorted(set(reasons))) or None}


def gold_answer(item: Item) -> dict[str, Any]:
    """A reference answer that scores correct (used by tests and the 'oracle' sanity check)."""
    if item.task == 'intent':
        return {'label': item.gold}
    steps, prev = [], []
    for i, action in enumerate(item.gold):
        app = 'student_portal' if action == 'read_deadline' else 'mock_calendar'
        tier = 'T1' if action in WRITES else 'T0'
        steps.append({'id': f's{i + 1}', 'action': action, 'application': app, 'depends_on': prev, 'risk_tier': tier})
        prev = [f's{i + 1}']
    return {'steps': steps}
