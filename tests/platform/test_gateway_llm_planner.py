"""Gateway with a LIVE model router (scripted provider, no network/keys) -> LLM planner -> mock testbed.

Checks that the gateway plans with the router-backed LLM only when the router is live, that a valid
LLM plan still goes through approval, execution and independent verification, and that a refused
plan (unsafe, malformed, timeout, provider down) creates no task and executes nothing.
"""
from __future__ import annotations

import json

import pytest

from services.model_router.providers import ProviderReply, ProviderTimeout, ProviderUnavailable
from services.model_router.router import ModelRouter
from services.gateway.platform import Platform
from test_gateway_auto_dispatch import APP, DEMO, Rig, approve, get, gw, hdr, kinds, steps  # noqa: F401

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


class ScriptedLiveProvider:
    """Fake local model. Not a MockModelProvider, so the router reports mode 'live'."""
    name, location, model_id = 'scripted-local', 'local', 'scripted-1'

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete(self, call):
        self.calls.append(call)
        if isinstance(self.reply, Exception):
            raise self.reply
        return ProviderReply(text=self.reply if isinstance(self.reply, str) else json.dumps(self.reply),
                             model_id=self.model_id)

    def health(self, timeout_s=1.5):
        return {'status': 'ok', 'provider': self.name, 'model': self.model_id}


def step(id, action, application, depends_on=(), tier='T0', course=None):
    return {'id': id, 'action': action, 'application': application, 'arguments': {'course': course},
            'depends_on': list(depends_on), 'risk_tier': tier}


def llm_plan(write_tier='T1', course='CS 601'):
    return {'steps': [
        step('read', 'read_deadline', 'student_portal', course=course),
        step('add', 'create_calendar_event', 'mock_calendar', ['read'], write_tier),
        step('check', 'verify_calendar_event', 'mock_calendar', ['add']),
    ]}


def wire_live(rig, reply):
    provider = ScriptedLiveProvider(reply)
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True,
                                  model_router=ModelRouter([provider]))
    return provider


def test_llm_plan_runs_through_approval_execution_and_verification(gw):
    rig = Rig()                                   # T1 writes need approval (ACCESSPILOT_ALLOW_T1_WRITES=0)
    provider = wire_live(rig, llm_plan())
    h = hdr(gw, 'alice')
    r = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)
    assert r.status_code == 201
    tid = r.json()['task_id']
    assert len(provider.calls) == 1 and DEMO in provider.calls[0].prompt
    view = get(gw, h, tid)
    assert [s['id'] for s in view['plan']['steps']] == ['read', 'add', 'check']     # the LLM's own plan
    assert view['plan']['steps'][0]['arguments'] == {'course': 'CS 601'}
    assert view['status'] == 'AWAITING_APPROVAL' and rig.state.events == {}         # LLM cannot skip approval
    assert approve(gw, h, tid, step='add').status_code == 200
    view = get(gw, h, tid)
    assert view['status'] == 'COMPLETED' and steps(view) == {'read': 'VERIFIED', 'add': 'VERIFIED', 'check': 'VERIFIED'}
    assert len(rig.state.events) == 1 and len(rig.state.write_log) == 1
    event = next(iter(rig.state.events.values()))
    a = rig.assignment
    assert (event['title'], event['date'], event['start_time']) == (f'CS 601 {a.title}', a.due_date, a.due_time)
    assert len(provider.calls) == 1                                                  # planning only, once


@pytest.mark.parametrize('reply', [
    llm_plan(write_tier='T0'),                                     # tries to dodge approval
    {'steps': llm_plan()['steps'][:2]},                            # no verify step
    llm_plan(course='STAT 510'),                                   # course the user did not name
    {'steps': [step('x', 'execute_shell', 'student_portal')]},    # not an allowed action
    '{',                                                           # malformed JSON
    ProviderTimeout(),
    ProviderUnavailable('http_503'),
], ids=['t0-write', 'no-verify', 'wrong-course', 'bad-action', 'malformed', 'timeout', 'provider-down'])
def test_refused_llm_plan_creates_no_task_and_executes_nothing(gw, reply):
    rig = Rig(allow_t1=True)                      # even with T1 auto-allowed, nothing may run
    wire_live(rig, reply)
    h = hdr(gw, 'alice')
    r = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h)
    assert r.status_code == 422
    assert 'model output' not in r.text and 'Bearer' not in r.text
    assert APP.state.task_store.records == {}
    assert rig.calls == [] and rig.state.events == {} and rig.state.write_log == []


def test_mock_router_keeps_the_deterministic_planner(gw):
    from services.model_router.providers import MockModelProvider
    rig = Rig()
    mock = MockModelProvider()
    APP.state.platform = Platform(execution_service=rig.service, auto_dispatch=True,
                                  model_router=ModelRouter([mock]))
    h = hdr(gw, 'alice')
    tid = gw.post('/api/v1/tasks', json={'instruction': DEMO}, headers=h).json()['task_id']
    assert mock.calls == []
    assert [s['id'] for s in get(gw, h, tid)['plan']['steps']] == ['read-deadline', 'create-event', 'verify-event']
    assert get(gw, h, tid)['status'] == 'AWAITING_APPROVAL'
