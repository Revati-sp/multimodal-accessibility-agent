"""LLM-backed planner through the real ModelRouter, with scripted providers. No network, no API keys.

The model only proposes a plan. Every proposal still goes through the router's schema check and then
all of planner.generate's deterministic rules; anything that fails raises PlannerError, so no task
is created and nothing can be dispatched.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from services.model_router.providers import (MockModelProvider, ProviderReply, ProviderTimeout,
                                             ProviderUnavailable)
from services.model_router.router import ModelRouter, build_router_from_env
from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.dispatch import idempotency_key
from services.orchestrator.llm_planner import (PLANNER_SCHEMA, PLANNER_SYSTEM, RouterPlannerModel,
                                               planner_model_from_router)
from services.orchestrator.planner import PlannerError, generate
from shared.schemas import RiskTier

_CLOCK = datetime(2026, 11, 17, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
_CONTEXT = {"task_id": "task-1", "clock": _CLOCK, "timezone": "America/Los_Angeles"}
DEMO = "Read my CS 601 assignment deadline and add it to my calendar."


@dataclass
class ScriptedProvider:
    """A fake *live* provider (not MockModelProvider, so the router reports mode 'live')."""

    reply: Any = None                      # dict/str to return, or an Exception to raise
    name: str = "scripted-local"
    location: str = "local"
    model_id: str = "scripted-1"
    calls: list = field(default_factory=list)

    def complete(self, call):
        self.calls.append(call)
        if isinstance(self.reply, Exception):
            raise self.reply
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return ProviderReply(text=text, model_id=self.model_id)

    def health(self, timeout_s: float = 1.5):
        return {"status": "ok", "provider": self.name, "model": self.model_id}


def step(id, action, application, depends_on=(), tier="T0", course=None):
    return {"id": id, "action": action, "application": application, "arguments": {"course": course},
            "depends_on": list(depends_on), "risk_tier": tier}


def good_plan(course="CS 601", write_tier="T1"):
    return {"steps": [
        step("read-deadline", "read_deadline", "student_portal", course=course),
        step("create-event", "create_calendar_event", "mock_calendar", ["read-deadline"], write_tier),
        step("verify-event", "verify_calendar_event", "mock_calendar", ["create-event"]),
    ]}


def llm(reply, **kw):
    provider = ScriptedProvider(reply)
    return RouterPlannerModel(ModelRouter([provider]), **kw), provider


def plan_with(reply, instruction=DEMO):
    model, provider = llm(reply)
    return generate(instruction, _CONTEXT, model=model), provider, model


def refused(reply, match, instruction=DEMO):
    model, provider = llm(reply)
    with pytest.raises(PlannerError, match=match) as caught:
        generate(instruction, _CONTEXT, model=model)
    return caught.value, provider, model


# ---- valid plan ---------------------------------------------------------------------------------------
def test_valid_llm_plan_is_validated_and_keeps_the_course():
    plan, provider, model = plan_with(good_plan())
    read, write, verify = plan.steps
    assert read.arguments == {"course": "CS 601"}
    assert "course" not in write.arguments and write.risk_tier == RiskTier.T1   # null course dropped
    assert write.arguments == {"timezone": "America/Los_Angeles"}             # only deterministic fields
    assert verify.arguments == {"idempotency_key": idempotency_key("task-1", write)}
    assert [s.status.value for s in plan.steps] == ["PENDING"] * 3           # proposal only
    (call,) = provider.calls
    assert call.role == "planner" and DEMO in call.prompt
    assert call.system == PLANNER_SYSTEM and call.json_schema == PLANNER_SCHEMA
    assert [r.outcome for r in model.last_records] == ["ok"]


def test_model_course_spelling_is_normalized_to_the_instruction():
    plan, _, _ = plan_with(good_plan(course="cs601"))
    assert plan.steps[0].arguments == {"course": "CS 601"}


def test_course_omitted_by_the_model_is_taken_from_the_instruction():
    plan, _, _ = plan_with(good_plan(course=None))
    assert plan.steps[0].arguments == {"course": "CS 601"}


def test_read_only_lookup_plan_is_allowed():
    plan, _, _ = plan_with({"steps": [step("read-deadline", "read_deadline", "student_portal", course="CS 601")]},
                           instruction="When is my CS 601 assignment due?")
    assert [s.action for s in plan.steps] == ["read_deadline"]


# ---- model output that fails the router's schema check ------------------------------------------------
@pytest.mark.parametrize("reply", [
    "{",                                                                   # malformed JSON
    "not json at all",
    {"plan": []},                                                          # missing steps
    {"steps": [dict(step("x", "execute_shell", "student_portal"))]},      # unsupported action
    {"steps": [dict(step("x", "read_deadline", "email"))]},               # unsupported application
    {"steps": [dict(step("x", "read_deadline", "student_portal", tier="T9"))]},   # invalid risk tier
    {"steps": [{**step("x", "read_deadline", "student_portal"), "arguments": {"course": None, "title": "x"}}]},
], ids=["malformed", "prose", "missing-steps", "action", "application", "risk-tier", "extra-argument"])
def test_off_schema_output_is_refused(reply):
    error, provider, model = refused(reply, "planner model unavailable")
    assert error.reasons == ("invalid_output",)
    assert len(provider.calls) == 2                                        # router: 1 bounded retry
    assert {r.outcome for r in model.last_records} == {"invalid_output"}


def test_empty_step_list_is_refused():
    refused({"steps": []}, "empty plan")


# ---- schema-valid output that breaks a deterministic rule ---------------------------------------------
def test_cyclic_dependencies_are_refused():
    refused({"steps": [step("a", "read_deadline", "student_portal", ["b"]),
                       step("b", "read_deadline", "student_portal", ["a"])]}, "cyclic plan")


def test_unknown_dependency_is_refused():
    refused({"steps": [step("a", "read_deadline", "student_portal", ["ghost"])]}, "invalid plan")


def test_missing_verification_step_is_refused():
    plan = good_plan()
    plan["steps"].pop()
    error, _, _ = refused(plan, "unsafe plan")
    assert error.reasons == ("write step has no verify step",)


def test_write_without_a_read_is_refused():
    error, _, _ = refused({"steps": [
        step("create-event", "create_calendar_event", "mock_calendar", tier="T1"),
        step("verify-event", "verify_calendar_event", "mock_calendar", ["create-event"]),
    ]}, "unsafe plan")
    assert error.reasons == ("write step must depend on a read",)


def test_model_cannot_down_tier_a_write_to_skip_approval():
    error, _, _ = refused(good_plan(write_tier="T0"), "unsafe plan")
    assert error.reasons == ("write step cannot be T0",)


def test_verify_that_checks_two_writes_is_refused():
    refused({"steps": [
        step("r", "read_deadline", "student_portal", course="CS 601"),
        step("w1", "create_calendar_event", "mock_calendar", ["r"], "T1"),
        step("w2", "create_calendar_event", "mock_calendar", ["r"], "T1"),
        step("v", "verify_calendar_event", "mock_calendar", ["w1", "w2"]),
    ]}, "verify step must check one write")


def test_excessive_number_of_steps_is_refused():
    refused({"steps": [step(f"s{i}", "read_deadline", "student_portal") for i in range(9)]}, "too many steps")


def test_model_cannot_invent_a_course():
    error, _, _ = refused(good_plan(course="CS 601"), "unsafe plan",
                          instruction="Add my next assignment deadline to my calendar")
    assert error.reasons == ("course not named in the instruction",)


def test_model_cannot_swap_the_course():
    error, _, _ = refused(good_plan(course="STAT 510"), "unsafe plan")
    assert error.reasons == ("course not named in the instruction",)


def test_ambiguous_course_instruction_is_refused_before_the_model_is_asked():
    _, provider, _ = refused(good_plan(), "ambiguous assignment",
                             instruction="Add my CS 601 and STAT 510 deadlines to my calendar")
    assert provider.calls == []


# ---- provider failures ------------------------------------------------------------------------------------
def test_model_timeout_fails_safely():
    error, provider, model = refused(ProviderTimeout(), "planner model unavailable")
    assert error.reasons == ("timeout",) and len(provider.calls) == 1


def test_provider_failure_fails_safely():
    error, _, _ = refused(ProviderUnavailable("http_503"), "planner model unavailable")
    assert error.reasons == ("unavailable",)


def test_unexpected_provider_error_fails_safely():
    error, _, _ = refused(RuntimeError("boom"), "planner model unavailable")
    assert error.reasons == ("error",)


def test_timeout_is_passed_to_the_provider():
    model, provider = llm(good_plan(), timeout_s=3.5)
    generate(DEMO, _CONTEXT, model=model)
    assert provider.calls[0].timeout_s == 3.5


# ---- privacy routing ---------------------------------------------------------------------------------------
def test_private_instruction_never_goes_to_a_cloud_model():
    cloud = ScriptedProvider(good_plan(), name="scripted-cloud", location="cloud")
    model = RouterPlannerModel(ModelRouter([cloud]))                       # default privacy: private
    with pytest.raises(PlannerError, match="planner model unavailable") as caught:
        generate(DEMO, _CONTEXT, model=model)
    assert caught.value.reasons == ("routing refused",) and cloud.calls == []


def test_public_privacy_may_use_cloud_then_local():
    cloud = ScriptedProvider(ProviderUnavailable("rate_limited"), name="scripted-cloud", location="cloud")
    local = ScriptedProvider(good_plan())
    model = RouterPlannerModel(ModelRouter([cloud, local]), privacy="public")
    plan = generate(DEMO, _CONTEXT, model=model)
    assert len(cloud.calls) == 1 and len(local.calls) == 1 and plan.steps[0].arguments == {"course": "CS 601"}


# ---- configuration / mock mode ---------------------------------------------------------------------------
def test_mock_mode_keeps_the_offline_deterministic_planner(monkeypatch):
    monkeypatch.setenv("MODEL_MODE", "mock")
    router = build_router_from_env()
    assert router.mode == "mock" and planner_model_from_router(router) is None
    assert planner_model_from_router(None) is None
    plan = generate(DEMO, _CONTEXT, model=planner_model_from_router(router))
    assert [s.id for s in plan.steps] == ["read-deadline", "create-event", "verify-event"]
    assert plan.steps[0].arguments == {"course": "CS 601"}


def test_mock_router_provider_is_never_used_as_a_planner():
    assert planner_model_from_router(ModelRouter([MockModelProvider()])) is None


def test_live_router_gives_the_llm_planner_with_env_settings():
    router = ModelRouter([ScriptedProvider(good_plan())])
    model = planner_model_from_router(router, env={"PLANNER_PRIVACY": "public", "PLANNER_TIMEOUT_S": "7"})
    assert isinstance(model, RouterPlannerModel) and model.privacy == "public" and model.timeout_s == 7.0
    defaults = planner_model_from_router(router, env={})
    assert defaults.privacy == "private" and defaults.timeout_s == 20.0
    for env in ({"PLANNER_PRIVACY": "anyone"}, {"PLANNER_TIMEOUT_S": "soon"}, {"PLANNER_TIMEOUT_S": "0"}):
        with pytest.raises(ValueError):
            planner_model_from_router(router, env=env)


def test_live_mode_without_a_router_still_refuses(monkeypatch):
    monkeypatch.setenv("MODEL_MODE", "live")
    with pytest.raises(PlannerError, match="live model is not wired"):
        generate(DEMO, _CONTEXT)


# ---- the store never keeps an unvalidated plan ------------------------------------------------------------
def test_refused_llm_plan_creates_no_task():
    store = MemoryTaskStore()
    model, _ = llm(good_plan(write_tier="T0"))
    with pytest.raises(PlannerError):
        store.create(DEMO, user_id="alice", model=model)
    assert store.records == {} and store.owners == {}


def test_valid_llm_plan_creates_a_task_awaiting_dispatch():
    store = MemoryTaskStore()
    model, _ = llm(good_plan())
    view = store.create(DEMO, user_id="alice", model=model)
    assert view.status.value == "CREATED" and store.owners[view.task_id] == "alice"
    assert view.plan.steps[0].arguments == {"course": "CS 601"}
    assert view.journal[0]["message"] == "Model-proposed plan validated; no external action executed"
