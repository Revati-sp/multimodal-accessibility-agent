"""Calendar target selection in the planner (mock vs Google test calendar). Offline, no model endpoint.

The deployment configuration (context["calendar_application"]) decides which calendar every calendar
step uses; neither the fixed mock plan nor an LLM can route a write elsewhere. Without a target the
planner behaves exactly as before. Every validation still applies.
"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from services.orchestrator.dispatch import idempotency_key
from services.orchestrator.planner import PlannerError, generate

_CLOCK = datetime(2026, 11, 17, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
DEMO = "Read my CS 601 assignment deadline and add it to my calendar."


def ctx(calendar=None):
    c = {"task_id": "task-1", "clock": _CLOCK, "timezone": "America/Los_Angeles"}
    if calendar is not None:
        c["calendar_application"] = calendar
    return c


class Scripted:
    def __init__(self, plan):
        self.raw, self.prompts = json.dumps(plan), []

    def complete(self, *, role, prompt, json_schema):
        self.prompts.append(prompt)
        return self.raw


def step(id, action, application, deps=(), tier="T0", course=None):
    return {"id": id, "action": action, "application": application, "arguments": {"course": course},
            "depends_on": list(deps), "risk_tier": tier}


def llm_plan(calendar="mock_calendar", write_tier="T1", with_verify=True, course="CS 601"):
    steps = [step("r", "read_deadline", "student_portal", course=course),
             step("w", "create_calendar_event", calendar, ["r"], write_tier)]
    if with_verify:
        steps.append(step("v", "verify_calendar_event", calendar, ["w"]))
    return {"steps": steps}


def apps(plan):
    return [s.application for s in plan.steps]


# ---- selection --------------------------------------------------------------------------------------------
def test_without_a_target_the_mock_plan_is_unchanged():
    assert apps(generate(DEMO, ctx())) == ["student_portal", "mock_calendar", "mock_calendar"]


def test_mock_target_keeps_the_mock_calendar():
    assert apps(generate(DEMO, ctx("mock_calendar"))) == ["student_portal", "mock_calendar", "mock_calendar"]


def test_google_target_uses_google_for_write_and_verify_and_portal_for_the_read():
    plan = generate(DEMO, ctx("google_calendar"))
    assert apps(plan) == ["student_portal", "google_calendar", "google_calendar"]
    read, write, verify = plan.steps
    assert read.arguments == {"course": "CS 601"}
    assert verify.arguments["idempotency_key"] == idempotency_key("task-1", write)   # bound to the Google write


@pytest.mark.parametrize("proposed,target", [("mock_calendar", "google_calendar"), ("google_calendar", "mock_calendar")])
def test_llm_cannot_choose_a_different_calendar_than_configured(proposed, target):
    model = Scripted(llm_plan(calendar=proposed))
    plan = generate(DEMO, ctx(target), model=model)
    assert apps(plan) == ["student_portal", target, target]
    assert f"Calendar application: {target}" in model.prompts[0]


def test_prompt_names_no_target_when_none_is_configured():
    model = Scripted(llm_plan())
    generate(DEMO, ctx(), model=model)
    assert "Calendar application" not in model.prompts[0]


def test_unknown_target_is_refused():
    with pytest.raises(PlannerError, match="unknown calendar application"):
        generate(DEMO, ctx("outlook"))


def test_named_source_still_sets_the_read_application_with_a_google_target():
    plan = generate("Read the canvas deadline for CS 601 and add it to my calendar", ctx("google_calendar"))
    assert apps(plan) == ["student_portal", "google_calendar", "google_calendar"]


# ---- every validation still holds with the Google target ---------------------------------------------------
@pytest.mark.parametrize("plan,match", [
    (llm_plan("google_calendar", write_tier="T0"), "unsafe plan"),
    (llm_plan("google_calendar", with_verify=False), "unsafe plan"),
    (llm_plan("google_calendar", course="STAT 510"), "unsafe plan"),
    ({"steps": [step("w", "create_calendar_event", "google_calendar", tier="T1"),
                step("v", "verify_calendar_event", "google_calendar", ["w"])]}, "unsafe plan"),
    ({"steps": [step("a", "read_deadline", "student_portal", ["b"]),
                step("b", "read_deadline", "student_portal", ["a"])]}, "cyclic plan"),
    ({"steps": [step(f"s{i}", "read_deadline", "student_portal") for i in range(9)]}, "too many steps"),
    ({"steps": [step("r", "read_deadline", "student_portal", course="CS 601"),
                step("w1", "create_calendar_event", "google_calendar", ["r"], "T1"),
                step("w2", "create_calendar_event", "google_calendar", ["r"], "T1"),
                step("v", "verify_calendar_event", "google_calendar", ["w1", "w2"])]}, "verify step must check one write"),
    ({"steps": [step("x", "execute_shell", "student_portal")]}, "unknown action"),
], ids=["t0-write", "no-verify", "wrong-course", "write-without-read", "cycle", "too-many", "two-writes-one-verify", "action"])
def test_validation_unchanged_with_google_target(plan, match):
    with pytest.raises(PlannerError, match=match):
        generate(DEMO, ctx("google_calendar"), model=Scripted(plan))


def test_ambiguous_course_still_refused_with_google_target():
    with pytest.raises(PlannerError, match="ambiguous assignment"):
        generate("Add my CS 601 and STAT 510 deadlines", ctx("google_calendar"))
