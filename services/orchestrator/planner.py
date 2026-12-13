"""Deterministic mock planner.

The model client returns fixed JSON. Dates, recipients, the deadline source,
and graph checks are applied here. A live provider is not called. This does
not execute a plan.
"""

from __future__ import annotations

from typing import Any, Protocol
import json
import re

from pydantic import ValidationError

from services.model_router.router import choose_provider
from services.speech_intent.dates import DateResolution, resolve_when
from shared.schemas import Plan, RiskTier, TaskStep

MAX_STEPS = 8
MAX_RETRIES = 2

_ACTIONS = {
    "read_deadline",
    "create_calendar_event",
    "update_calendar_event",
    "read_calendar_event",
    "verify_calendar_event",
}
_APPLICATIONS = {"student_portal", "google_calendar", "mock_calendar"}
_WRITE_ACTIONS = {"create_calendar_event", "update_calendar_event"}
_READ_ACTIONS = {"read_deadline", "read_calendar_event"}
_CALENDAR_ACTIONS = {"create_calendar_event", "update_calendar_event", "read_calendar_event", "verify_calendar_event"}
CALENDAR_APPLICATIONS = ("mock_calendar", "google_calendar")
_PLAN_SCHEMA = {"type": "object", "required": ["steps"]}

# A course code such as "CS 601", "cs601" or "HCI-520": 2-4 letters, then 3 digits. Short words that
# precede a number in ordinary speech ("at 530", "by 900") are not course codes.
_COURSE_CODE = re.compile(r"\b([A-Za-z]{2,4})[\s-]?(\d{3})\b")
_NOT_A_COURSE = frozenset({"at", "by", "on", "in", "to", "for", "and", "the", "due", "from", "my", "of", "am", "pm"})

_MOCK_PLAN = {
    "steps": [
        {
            "id": "read-deadline",
            "action": "read_deadline",
            "application": "student_portal",
            "depends_on": [],
            "risk_tier": "T0",
        },
        {
            "id": "create-event",
            "action": "create_calendar_event",
            "application": "mock_calendar",
            "depends_on": ["read-deadline"],
            "risk_tier": "T1",
        },
        {
            "id": "verify-event",
            "action": "verify_calendar_event",
            "application": "mock_calendar",
            "depends_on": ["create-event"],
            "risk_tier": "T0",
        },
    ]
}


class PlannerError(ValueError):
    def __init__(self, message: str, reasons: tuple[str, ...] = ()):
        self.reasons = reasons
        detail = f"{message}: {', '.join(reasons)}" if reasons else message
        super().__init__(detail)


class ModelClient(Protocol):
    def complete(self, *, role: str, prompt: str, json_schema: dict[str, Any]) -> str:
        """Return a JSON plan. Implementations must not perform external writes."""


class MockModelClient:
    """Fixed three-step plan. The instruction does not change the JSON."""

    def complete(self, *, role: str, prompt: str, json_schema: dict[str, Any]) -> str:
        return json.dumps(_MOCK_PLAN)


def generate(instruction: str, context: dict[str, Any], *, model: ModelClient | None = None) -> Plan:
    if not isinstance(instruction, str) or not instruction.strip():
        raise PlannerError("instruction is required")
    task_id = context.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise PlannerError("task_id is required")
    version = context.get("plan_version", 1)
    if not isinstance(version, int) or version < 1:
        raise PlannerError("plan_version must be >= 1")
    resolution = resolve_when(instruction, clock=context.get("clock"), timezone=context.get("timezone"))
    if not resolution.ok:
        raise PlannerError("cannot build a plan", resolution.errors)
    selector = assignment_selector(instruction)  # ambiguous course: refuse before any model is asked
    calendar = context.get("calendar_application")
    if calendar is not None and calendar not in CALENDAR_APPLICATIONS:
        raise PlannerError("unknown calendar application")
    target = f"Calendar application: {calendar}\n" if calendar else ""
    client = model if model is not None else _mock_client()
    raw = client.complete(
        role="planner",
        prompt=f"Plan this instruction as JSON.\n{target}{instruction.strip()}",
        json_schema=_PLAN_SCHEMA,
    )
    payload = _parse_payload(raw)
    steps = _steps(payload, version, resolution, selector, calendar)
    _check_writes(steps)
    bind_verify_keys(task_id, steps)
    try:
        return Plan(task_id=task_id, goal=instruction.strip(), version=version, steps=steps)
    except ValidationError as exc:
        text = str(exc)
        if "cyclic" in text:
            raise PlannerError("cyclic plan") from exc
        raise PlannerError("invalid plan") from exc


def _mock_client() -> MockModelClient:
    decision = choose_provider("planner")
    if decision.provider != "mock":
        raise PlannerError("live model is not wired")
    return MockModelClient()


def _parse_payload(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlannerError("malformed model JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("steps"), list):
        raise PlannerError("malformed model JSON")
    return payload


def assignment_selector(instruction: str) -> dict[str, str]:
    """Which assignment the user named, for the ``read_deadline`` step. Deterministic; no model.

    One course code in the instruction -> ``{"course": "CS 601"}``; the portal then must find exactly one
    assignment for it, or the read fails (it never guesses). No course code -> ``{}`` (the read succeeds only
    if the portal has a single assignment). Two different course codes -> ``PlannerError``: the request is
    ambiguous and nothing is planned.
    """
    courses = []
    for letters, digits in _COURSE_CODE.findall(instruction):
        if letters.lower() in _NOT_A_COURSE:
            continue
        code = f"{letters.upper()} {digits}"
        if code not in courses:
            courses.append(code)
    if len(courses) > 1:
        raise PlannerError("cannot build a plan", ("ambiguous assignment: more than one course named",))
    return {"course": courses[0]} if courses else {}


def _steps(payload: dict[str, Any], version: int, resolution: DateResolution,
           selector: dict[str, str] | None = None, calendar: str | None = None) -> list[TaskStep]:
    raw_steps = payload["steps"]
    if not raw_steps:
        raise PlannerError("empty plan")
    if len(raw_steps) > MAX_STEPS:
        raise PlannerError("too many steps")
    steps: list[TaskStep] = []
    for raw in raw_steps:
        if not isinstance(raw, dict):
            raise PlannerError("malformed model JSON")
        action = raw.get("action")
        if action not in _ACTIONS:
            raise PlannerError("unknown action")
        application = raw.get("application")
        if action == "read_deadline" and resolution.source_application is not None:
            application = resolution.source_application
        if action in _CALENDAR_ACTIONS and calendar is not None:
            # Deployment configuration, not the plan, decides which calendar is touched.
            application = calendar
        if application not in _APPLICATIONS:
            raise PlannerError("unknown application")
        risk = raw.get("risk_tier", "T0")
        if risk not in {"T0", "T1", "T2", "T3"}:
            raise PlannerError("unknown risk tier")
        step_id = raw.get("id")
        depends = raw.get("depends_on", [])
        retries = raw.get("retries", 0)
        if not isinstance(step_id, str) or not step_id:
            raise PlannerError("malformed model JSON")
        if not isinstance(depends, list) or not all(isinstance(item, str) for item in depends):
            raise PlannerError("malformed model JSON")
        if not isinstance(retries, int) or retries < 0 or retries > MAX_RETRIES:
            raise PlannerError("retry limit exceeded")
        raw_arguments = raw.get("arguments") or {}
        if not isinstance(raw_arguments, dict):
            raise PlannerError("malformed model JSON")
        arguments = dict(raw_arguments)
        model_course = arguments.pop("course", None)
        if action == "read_deadline":
            _check_model_course(model_course, selector or {})
            if selector:
                arguments.update(selector)  # the user's words choose the assignment, not the model
        if action in _WRITE_ACTIONS:
            arguments.update(_schedule_arguments(resolution))
        steps.append(
            TaskStep(
                id=step_id,
                plan_version=version,
                action=action,
                application=application,
                arguments=arguments,
                depends_on=depends,
                risk_tier=RiskTier(risk),
            )
        )
    return steps


def bind_verify_keys(task_id: str, steps: list[TaskStep]) -> None:
    """Point each verify step at the one write it depends on.

    The key is the same value dispatch will send for that write. A verify step
    with no write dependency, or with more than one, is rejected.
    """
    from services.orchestrator.dispatch import idempotency_key

    by_id = {step.id: step for step in steps}
    for step in steps:
        if step.action != "verify_calendar_event":
            continue
        writes = [
            by_id[dep]
            for dep in step.depends_on
            if dep in by_id and by_id[dep].action in _WRITE_ACTIONS
        ]
        if len(writes) != 1:
            raise PlannerError("verify step must check one write")
        step.arguments["idempotency_key"] = idempotency_key(task_id, writes[0])


def _check_model_course(model_course: Any, selector: dict[str, str]) -> None:
    """A course proposed by the model must be the one the user named. A model may not invent one."""
    if model_course is None:
        return
    if not isinstance(model_course, str) or not model_course.strip():
        raise PlannerError("malformed model JSON")
    try:
        proposed = assignment_selector(model_course).get("course")
    except PlannerError:
        proposed = None
    if proposed is None or proposed != selector.get("course"):
        raise PlannerError("unsafe plan", ("course not named in the instruction",))


def _check_writes(steps: list[TaskStep]) -> None:
    """Structure every calendar write must have, whoever proposed the plan.

    A write reads its data first, is at least T1 (a plan cannot down-tier it below the approval policy),
    and has a verify step that depends on it, so completion can only follow an independent read-back.
    """
    by_id = {step.id: step for step in steps}
    for step in steps:
        if step.action not in _WRITE_ACTIONS:
            continue
        if step.risk_tier == RiskTier.T0:
            raise PlannerError("unsafe plan", ("write step cannot be T0",))
        if not any(by_id.get(dep) is not None and by_id[dep].action in _READ_ACTIONS for dep in step.depends_on):
            raise PlannerError("unsafe plan", ("write step must depend on a read",))
        if not any(other.action == "verify_calendar_event" and step.id in other.depends_on for other in steps):
            raise PlannerError("unsafe plan", ("write step has no verify step",))


def _schedule_arguments(resolution: DateResolution) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    if resolution.date is not None:
        arguments["date"] = resolution.date.isoformat()
    if resolution.time is not None:
        clock = resolution.time.strftime("%H:%M")
        arguments["time"] = clock
        arguments["start_time"] = clock
    if resolution.timezone is not None:
        arguments["timezone"] = resolution.timezone
    if resolution.remind_offset_minutes is not None:
        arguments["remind_offset_minutes"] = resolution.remind_offset_minutes
    return arguments
