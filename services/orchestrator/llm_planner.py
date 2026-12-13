"""LLM-backed planner model, through the existing model router (no separate client or provider code).

    model = planner_model_from_router(platform.model_router)   # None unless the router is live
    plan = generate(instruction, context, model=model)         # planner.py validates everything

The model only PROPOSES steps. ``RouterPlannerModel.complete`` returns JSON text that already passed
the router's schema check; ``planner.generate`` then applies every deterministic rule (allowlists,
graph, limits, risk tiers, required read + verify around writes, course must come from the
instruction, verify-key binding). The orchestrator, approval gate, execution router, write journal
and verifier stay authoritative. Nothing here calls a tool or touches a calendar.

Opt-in: the gateway uses this only when MODEL_MODE=live built a live router. With MODEL_MODE=mock the
deterministic mock planner is used and no model is called.

Environment:
  PLANNER_PRIVACY    private (default; user text goes to LOCAL models only) | restricted | public
                     (public lets the router try the hosted provider first)
  PLANNER_TIMEOUT_S  per-provider timeout in seconds (default 20)
"""
from __future__ import annotations

import json
import os
from typing import Any

from shared.schemas import TaskStep

from services.orchestrator.planner import MAX_STEPS, PlannerError

ACTIONS = list(TaskStep.model_fields['action'].annotation.__args__)
APPLICATIONS = list(TaskStep.model_fields['application'].annotation.__args__)

# Strict structured-output schema: every property required, no extra properties, so the model cannot
# send free-form arguments (dates, titles, idempotency keys). Only an optional course selector.
PLANNER_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {'steps': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {
            'id': {'type': 'string'},
            'action': {'type': 'string', 'enum': ACTIONS},
            'application': {'type': 'string', 'enum': APPLICATIONS},
            'arguments': {
                'type': 'object',
                'properties': {'course': {'type': ['string', 'null']}},
                'required': ['course'],
                'additionalProperties': False,
            },
            'depends_on': {'type': 'array', 'items': {'type': 'string'}},
            'risk_tier': {'type': 'string', 'enum': ['T0', 'T1', 'T2', 'T3']},
        },
        'required': ['id', 'action', 'application', 'arguments', 'depends_on', 'risk_tier'],
        'additionalProperties': False,
    }}},
    'required': ['steps'],
    'additionalProperties': False,
}

PLANNER_SYSTEM = (
    'You propose steps for an accessible student task assistant. You do not run anything; a separate '
    'system checks, approves and executes your plan. Use ONLY these actions: ' + ', '.join(ACTIONS) + '. '
    'read_deadline reads an assignment due date from application student_portal. Calendar actions use '
    'the calendar application named in the request (mock_calendar if none is named). A create/update must depend on the read that supplies its data and must be '
    'followed by exactly one verify_calendar_event that depends on it. Reads and verifies are risk_tier T0; '
    'creates/updates are T1. Use the fewest steps (at most ' + str(MAX_STEPS) + '); never write when the user '
    'only asks to look something up. If the user names a course code (for example "CS 601"), put it in '
    'arguments.course of the read_deadline step, written as in the request; otherwise use null. Never invent '
    'a course. Every step has arguments {"course": ...}; use null on every step except read_deadline. '
    'Each step: id (short, unique), action, application, arguments, depends_on (list of step ids), risk_tier. '
    'Reply with JSON only: {"steps": [...]}.'
)

_PRIVACY = ('private', 'restricted', 'public')


class RouterPlannerModel:
    """Implements the planner's ``ModelClient`` protocol on top of ``ModelRouter.infer``."""

    def __init__(self, router: Any, *, privacy: str = 'private', timeout_s: float = 20.0) -> None:
        if privacy not in _PRIVACY:
            raise ValueError(f'PLANNER_PRIVACY must be one of {_PRIVACY}')
        if not timeout_s > 0:
            raise ValueError('PLANNER_TIMEOUT_S must be > 0')
        self.router, self.privacy, self.timeout_s = router, privacy, timeout_s
        self.last_records: list[Any] = []   # log-safe InferenceRecords of the last call (no prompt/output text)

    def complete(self, *, role: str, prompt: str, json_schema: dict[str, Any]) -> str:
        # ``json_schema`` from the planner is ignored on purpose: the strict PLANNER_SCHEMA is what the
        # provider must follow and what the router validates.
        from services.model_router.router import InferenceFailed, RoutingRefused
        try:
            result = self.router.infer(role, prompt, PLANNER_SCHEMA, self.privacy, timeout_s=self.timeout_s,
                                       system=PLANNER_SYSTEM)
        except RoutingRefused as exc:
            self.last_records = []
            raise PlannerError('planner model unavailable', ('routing refused',)) from exc
        except InferenceFailed as exc:
            self.last_records = list(exc.records)
            outcomes = sorted({r.outcome for r in exc.records}) or ['no provider']
            raise PlannerError('planner model unavailable', tuple(outcomes)) from exc
        except Exception as exc:  # router bug or misconfiguration: fail closed, never plan
            self.last_records = []
            raise PlannerError('planner model unavailable', (type(exc).__name__,)) from exc
        self.last_records = list(result.records)
        return json.dumps(result.parsed)


def planner_model_from_router(router: Any, env: dict[str, str] | None = None) -> RouterPlannerModel | None:
    """The LLM planner model if ``router`` is a live router; None (deterministic mock planner) otherwise."""
    if router is None or getattr(router, 'mode', 'mock') != 'live':
        return None
    env = dict(os.environ if env is None else env)
    try:
        timeout_s = float(env.get('PLANNER_TIMEOUT_S', '20'))
    except ValueError as exc:
        raise ValueError('PLANNER_TIMEOUT_S must be a number') from exc
    return RouterPlannerModel(router, privacy=env.get('PLANNER_PRIVACY', 'private').strip() or 'private',
                              timeout_s=timeout_s)
