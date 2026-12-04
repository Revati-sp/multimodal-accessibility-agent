"""Compare naive restart with the orchestrator's selective date correction.

Both policies see the same simulated traces. A mock calendar records writes.
Nothing here calls a live model, a recognizer, or a real calendar.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.planner import generate
from services.speech_intent.dates import resolve_when
from shared.schemas import ExecutionRequest, ExecutionResult, StepStatus, TaskStatus, VerificationResult

_CLOCK = datetime(2026, 11, 17, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
_ZONE = "America/Los_Angeles"
_USER = "ramya"
_INITIAL = "Remind me 30 minutes before Thursday at 4 pm"
_CORRECTION = "Remind me Friday at 5 pm"
_WRITE_ACTIONS = frozenset({"create_calendar_event", "update_calendar_event"})
_ACTION_MS = {
    "read_deadline": 30,
    "create_calendar_event": 80,
    "update_calendar_event": 80,
    "read_calendar_event": 30,
    "verify_calendar_event": 40,
}
_RECONCILE_MS = 25


@dataclass(frozen=True)
class Trace:
    name: str
    stop_before: str


@dataclass(frozen=True)
class IssuedCall:
    step_id: str
    action: str


@dataclass(frozen=True)
class CorrectionOutcome:
    policy: str
    trace: str
    correct_final_state: bool
    repeated_actions: int
    time_ms: int
    invalid_external_effects: int
    live_events: tuple[tuple[str, str], ...]
    prefix_calls: tuple[str, ...]
    post_calls: tuple[str, ...]
    task_status: str


TRACES = (
    Trace("verified_write_then_new_date", "verify-event"),
    Trace("verified_read_then_new_date", "create-event"),
)


class CalendarWorld:
    """Records portal reads and live calendar events. Reconcile removes a matching event."""

    def __init__(self):
        self.issued: list[IssuedCall] = []
        self.events: dict[str, dict[str, str]] = {}
        self.reconciled: list[str] = []

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        self.issued.append(IssuedCall(request.step.id, request.step.action))
        external_id = None
        if request.step.action in _WRITE_ACTIONS:
            clock = request.step.arguments.get("time")
            start = request.step.arguments.get("start_time")
            if clock != start:
                raise RuntimeError("time and start_time differ")
            external_id = f"evt-{len(self.events) + 1}"
            self.events[external_id] = {
                "step_id": request.step.id,
                "date": str(request.step.arguments.get("date")),
                "time": str(clock),
                "start_time": str(start),
            }
        return ExecutionResult(
            task_id=request.task_id,
            step_id=request.step.id,
            plan_version=request.step.plan_version,
            route="API",
            outcome="SUCCESS",
            idempotency_key=request.idempotency_key,
            external_id=external_id,
            evidence={"source": "correction-eval"},
        )

    def compensate(self, task_id: str, step, plan_version: int) -> None:
        del task_id, plan_version
        if step.action not in _WRITE_ACTIONS:
            return
        self.reconciled.append(step.id)
        date = str(step.arguments.get("date"))
        clock = str(step.arguments.get("time"))
        stale = [
            event_id
            for event_id, event in self.events.items()
            if event["step_id"] == step.id and event["date"] == date and event["time"] == clock
        ]
        for event_id in stale:
            del self.events[event_id]


def compare_correction_policies() -> tuple[CorrectionOutcome, ...]:
    """Run each trace through both policies and return one measured row per run."""
    rows: list[CorrectionOutcome] = []
    for trace in TRACES:
        selective = _run_selective(trace)
        naive = _run_naive(trace, selective.invalidated_verified_writes)
        if selective.prefix_calls != naive.prefix_calls:
            raise RuntimeError("policies did not share a prefix")
        rows.append(selective.outcome)
        rows.append(naive.outcome)
    return tuple(rows)


@dataclass(frozen=True)
class _Run:
    outcome: CorrectionOutcome
    invalidated_verified_writes: frozenset[str]
    prefix_calls: tuple[str, ...]


def _run_selective(trace: Trace) -> _Run:
    store, world, task, prefix = _prepare(trace)
    verified_before = _verified_ids(task)
    issued_before = len(world.issued)
    reconciled_before = len(world.reconciled)
    store.interrupt(
        task.task_id,
        "CORRECT",
        _CORRECTION,
        clock=_CLOCK,
        timezone=_ZONE,
        reconcile=world.compensate,
    )
    invalidated = frozenset(
        step.id
        for step in task.plan.steps
        if step.status == StepStatus.INVALIDATED and step.id in verified_before and step.action in _WRITE_ACTIONS
    )
    store.interrupt(task.task_id, "RESUME")
    _dispatch(store, task.task_id, world)
    outcome = _score(
        "selective",
        trace.name,
        task,
        world,
        prefix,
        issued_before,
        reconciled_before,
        verified_before,
        invalidated,
    )
    return _Run(outcome, invalidated, prefix)


def _run_naive(trace: Trace, invalidated_verified_writes: frozenset[str]) -> _Run:
    store, world, task, prefix = _prepare(trace)
    verified_before = _verified_ids(task)
    issued_before = len(world.issued)
    version = task.plan.version + 1
    task.instruction = _CORRECTION
    task.plan = generate(
        _CORRECTION,
        {"task_id": task.task_id, "plan_version": version, "clock": _CLOCK, "timezone": _ZONE},
    )
    task.status = TaskStatus.READY
    task.journal.append({
        "kind": "task.interrupted",
        "action": "CORRECT",
        "plan_version": version,
        "policy": "naive_restart",
    })
    _dispatch(store, task.task_id, world)
    outcome = _score(
        "naive_restart",
        trace.name,
        task,
        world,
        prefix,
        issued_before,
        0,
        verified_before,
        invalidated_verified_writes,
    )
    return _Run(outcome, invalidated_verified_writes, prefix)


def _prepare(trace: Trace):
    store = MemoryTaskStore()
    world = CalendarWorld()
    task = store.create(_INITIAL, clock=_CLOCK, timezone=_ZONE)
    names = [step.id for step in task.plan.steps]
    if trace.stop_before not in names:
        raise ValueError("unknown checkpoint")
    for step in task.plan.steps[names.index(trace.stop_before):]:
        step.status = StepStatus.BLOCKED
    _dispatch(store, task.task_id, world)
    for step in task.plan.steps:
        if step.status == StepStatus.BLOCKED:
            step.status = StepStatus.PENDING
    prefix = tuple(call.step_id for call in world.issued)
    return store, world, task, prefix


def _dispatch(store: MemoryTaskStore, task_id: str, world: CalendarWorld) -> None:
    store.dispatch(
        task_id,
        executor=world.execute,
        user_id=_USER,
        verifier=_verified,
        allow_reversible_writes=True,
    )


def _verified(result: ExecutionResult, expected: dict) -> VerificationResult:
    del expected
    return VerificationResult(
        task_id=result.task_id,
        step_id=result.step_id,
        status="VERIFIED",
        evidence={"source": "correction-eval"},
    )


def _score(
    policy: str,
    trace: str,
    task,
    world: CalendarWorld,
    prefix: tuple[str, ...],
    issued_before: int,
    reconciled_before: int,
    verified_before: frozenset[str],
    invalidated_verified_writes: frozenset[str],
) -> CorrectionOutcome:
    post = world.issued[issued_before:]
    repeated = sum(1 for call in post if call.step_id in verified_before)
    invalid = sum(
        1
        for call in post
        if call.step_id in invalidated_verified_writes and call.action in _WRITE_ACTIONS
    )
    time_ms = sum(_ACTION_MS[call.action] for call in post)
    time_ms += _RECONCILE_MS * (len(world.reconciled) - reconciled_before)
    live = tuple(sorted((event["date"], event["time"]) for event in world.events.values()))
    read_kept = any(
        step.id == "read-deadline" and step.status == StepStatus.VERIFIED for step in task.plan.steps
    )
    return CorrectionOutcome(
        policy=policy,
        trace=trace,
        correct_final_state=live == (_expected_schedule(),) and read_kept,
        repeated_actions=repeated,
        time_ms=time_ms,
        invalid_external_effects=invalid,
        live_events=live,
        prefix_calls=prefix,
        post_calls=tuple(call.step_id for call in post),
        task_status=task.status.value,
    )


def _verified_ids(task) -> frozenset[str]:
    return frozenset(step.id for step in task.plan.steps if step.status == StepStatus.VERIFIED)


def _expected_schedule() -> tuple[str, str]:
    resolution = resolve_when(_CORRECTION, clock=_CLOCK, timezone=_ZONE)
    if not resolution.ok or resolution.date is None or resolution.time is None:
        raise RuntimeError("correction did not resolve a schedule")
    return resolution.date.isoformat(), resolution.time.strftime("%H:%M")
