"""Dispatch calls ExecutionService.execute once per eligible step.

The service result sets the step. The orchestrator sets COMPLETED only when every
active step is verified. The calendar and portal here are the offline testbed.
"""

import pytest
from fastapi.testclient import TestClient

from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.adapters.mock_portal_api import MockPortalApiAdapter
from services.execution.events import InMemoryEventSink, NextAction
from services.execution.router import ExecutionRouter
from services.execution.service import ExecutionService, StepOutcome
from services.execution.write_journal import InMemoryWriteJournal
from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.dispatch import idempotency_key
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader
from shared.schemas import ExecutionResult, StepStatus, TaskStatus
from testbed.app import create_app
from testbed.form_post_adapter import FormPostCalendarAdapter
from testbed.state import TestbedState

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
_USER = "ramya"


def _service(state: TestbedState) -> ExecutionService:
    client = TestClient(create_app(state))
    readers = [MockCalendarRestReader(client), MockCalendarUiReader(client)]
    router = ExecutionRouter(
        [MockCalendarApiAdapter(client), FormPostCalendarAdapter(client), MockPortalApiAdapter(client)],
        journal=InMemoryWriteJournal(),
        verifier=CalendarVerifier(CompositeReader(readers)),
    )
    return ExecutionService({"mock_calendar": router, "student_portal": router}, InMemoryEventSink())


def _watch(service: ExecutionService, store: MemoryTaskStore, task_id: str):
    calls = []
    during = []
    real = service.execute

    def execute(request):
        calls.append(request.step.id)
        during.append(store.get(task_id).status)
        return real(request)

    service.execute = execute
    return calls, during


def test_each_eligible_step_is_executed_once_and_the_orchestrator_completes_the_task():
    state = TestbedState()
    state.reset(seed=1, scenario="S1")
    service = _service(state)
    store = MemoryTaskStore()
    view = store.create("Create a calendar reminder for my assignment")
    assignment = state.assignments[0]
    read, write, verify = view.plan.steps
    read.arguments["assignment_id"] = assignment.id
    assert "title" not in write.arguments
    calls, during = _watch(service, store, view.task_id)
    store.dispatch(view.task_id, service=service, user_id=_USER, allow_reversible_writes=True)

    assert calls == ["read-deadline", "create-event", "verify-event"]
    assert during == [TaskStatus.EXECUTING, TaskStatus.EXECUTING, TaskStatus.EXECUTING]
    assert [step.status for step in view.plan.steps] == [StepStatus.VERIFIED, StepStatus.VERIFIED, StepStatus.VERIFIED]
    assert view.status == TaskStatus.COMPLETED
    assert view.journal[-1]["kind"] == "task.completed"
    assert len(state.events) == 1
    event = next(iter(state.events.values()))
    assert event["title"] == f"{assignment.course} {assignment.title}"
    assert event["date"] == assignment.due_date
    assert event["start_time"] == assignment.due_time
    assert write.arguments["title"] == event["title"]
    assert write.arguments["date"] == event["date"]
    assert write.arguments["start_time"] == event["start_time"]
    assert verify.arguments["idempotency_key"] == idempotency_key(view.task_id, write)
    store.dispatch(view.task_id, service=service, user_id=_USER, allow_reversible_writes=True)
    assert calls == ["read-deadline", "create-event", "verify-event"]


def test_a_failed_read_does_not_execute_later_steps_or_complete_the_task():
    state = TestbedState()
    state.reset(seed=1, scenario="S1")
    service = _service(state)
    store = MemoryTaskStore()
    view = store.create("Create a calendar reminder for my assignment")
    calls, _during = _watch(service, store, view.task_id)
    store.dispatch(view.task_id, service=service, user_id=_USER, allow_reversible_writes=True)
    assert calls == ["read-deadline"]
    assert view.plan.steps[0].status == StepStatus.FAILED
    assert view.plan.steps[1].status == StepStatus.PENDING
    assert view.status == TaskStatus.FAILED
    assert len(state.events) == 0


def test_verified_read_without_a_due_date_does_not_send_the_write():
    store = MemoryTaskStore()
    view = store.create("Create a calendar reminder for my assignment")
    calls = []

    class Service:
        def execute(self, request):
            calls.append(request.step.action)
            return StepOutcome(
                task_id=request.task_id,
                step_id=request.step.id,
                plan_version=request.step.plan_version,
                action=request.step.action,
                idempotency_key=request.idempotency_key,
                decision="READ_OK",
                step_status=StepStatus.VERIFIED,
                next_action=NextAction.CONTINUE,
                retry_safe=False,
                risk_tier=request.step.risk_tier,
                execution=ExecutionResult(
                    task_id=request.task_id,
                    step_id=request.step.id,
                    plan_version=request.step.plan_version,
                    route="API",
                    outcome="SUCCESS",
                    idempotency_key=request.idempotency_key,
                    evidence={"assignment": {"title": "Essay"}},
                ),
            )

    store.dispatch(view.task_id, service=Service(), user_id=_USER, allow_reversible_writes=True)
    assert calls == ["read_deadline"]
    assert view.status == TaskStatus.ESCALATED
    assert view.plan.steps[1].status == StepStatus.PENDING
    assert "title" not in view.plan.steps[1].arguments


def test_dispatch_accepts_either_the_service_or_an_executor():
    store = MemoryTaskStore()
    view = store.create("Create a calendar reminder for my assignment")
    with pytest.raises(ValueError, match="invalid transition"):
        store.dispatch(view.task_id, user_id=_USER)
    with pytest.raises(ValueError, match="invalid transition"):
        store.dispatch(
            view.task_id,
            user_id=_USER,
            executor=lambda request: None,
            service=object(),
        )
