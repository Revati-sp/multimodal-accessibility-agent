"""Deterministic mock orchestrator. Does not claim to be a real LLM agent."""
from uuid import uuid4
from services.orchestrator.dispatch import apply_control, record_decision, run_dispatch
from services.orchestrator.planner import bind_verify_keys, generate
from services.speech_intent.dates import resolve_when
from shared.schemas import Plan, TaskStatus, StepStatus, TaskView

_TERMINAL = frozenset({TaskStatus.COMPLETED, TaskStatus.CANCELLED})
_WRITE_ACTIONS = frozenset({"create_calendar_event", "update_calendar_event"})

class MemoryTaskStore:
    def __init__(self):
        self.records = {}
        self.owners = {}
        self.approvals = {}
        self.awaiting = {}
        self.approval_requests = set()
        self.attempts = {}
    def create(self, instruction, *, user_id=None, clock=None, timezone=None, model=None, calendar_application=None):
        """``model``: planner ModelClient (e.g. the router-backed LLM planner); None = deterministic mock.
        ``calendar_application``: 'mock_calendar' or 'google_calendar' for every calendar step; None = as planned."""
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("invalid transition")
        tid=str(uuid4())
        context={"task_id": tid}
        if clock is not None:
            context["clock"]=clock
        if timezone is not None:
            context["timezone"]=timezone
        if calendar_application is not None:
            context["calendar_application"]=calendar_application
        plan=generate(instruction, context, model=model)
        message="Mock plan created; no external action executed" if model is None else "Model-proposed plan validated; no external action executed"
        view=TaskView(task_id=tid,instruction=instruction,status=TaskStatus.CREATED,plan=plan,journal=[{"kind":"task.created","message":message}])
        self.records[tid]=view
        if user_id is not None:
            self.owners[tid]=user_id.strip()
        return view
    def get(self,tid):return self.records.get(tid)
    def interrupt(self, tid, kind, instruction=None, *, clock=None, timezone=None, reconcile=None):
        obj=self.records[tid]
        if kind=='STATUS':
            _journal(obj, kind)
            return obj
        if obj.status in _TERMINAL or kind not in {'PAUSE','RESUME','STOP','CORRECT'}:
            raise ValueError('invalid transition')
        handoff = reconcile or _no_reconcile
        inflight = []
        if kind=='PAUSE':
            inflight = _running_ids(obj)
            _handoff_running_writes(obj, handoff)
            obj.status=TaskStatus.PAUSED
        elif kind=='RESUME':
            if obj.status!=TaskStatus.PAUSED:
                raise ValueError('invalid transition')
            obj.status=TaskStatus.READY
        elif kind=='STOP':
            inflight = _running_ids(obj)
            _handoff_running_writes(obj, handoff)
            obj.status=TaskStatus.CANCELLED
        else:
            if not instruction or not str(instruction).strip():
                raise ValueError('invalid transition')
            _correct(obj, tid, instruction, clock=clock, timezone=timezone, reconcile=handoff)
        if inflight:
            _journal(obj, kind, reconcile_step_ids=inflight)
        else:
            _journal(obj, kind)
        return obj

    def dispatch(self, task_id, *, executor=None, service=None, user_id, verifier=None, plan_version=None, now=None, allow_reversible_writes=False):
        return run_dispatch(
            self,
            task_id,
            executor=executor,
            service=service,
            user_id=user_id,
            verifier=verifier,
            plan_version=plan_version,
            now=now,
            allow_reversible_writes=allow_reversible_writes,
        )

    def decide(self, task_id, step_id, *, approved, user_id, plan_version, expires_at, now=None):
        return record_decision(
            self,
            task_id,
            step_id,
            approved=approved,
            user_id=user_id,
            plan_version=plan_version,
            expires_at=expires_at,
            now=now,
        )

    def apply_text(self, text, *, user_id, active_task_id=None, now=None, expires_at=None, clock=None, timezone=None):
        return apply_control(
            self,
            text,
            user_id=user_id,
            active_task_id=active_task_id,
            now=now,
            expires_at=expires_at,
            clock=clock,
            timezone=timezone,
        )

def _no_reconcile(task_id, step, plan_version):
    return None

def _running_ids(task):
    return [step.id for step in task.plan.steps if step.status == StepStatus.RUNNING]

def _handoff_running_writes(task, reconcile):
    for step in task.plan.steps:
        if step.status == StepStatus.RUNNING and step.action in _WRITE_ACTIONS:
            reconcile(task.task_id, step, task.plan.version)

def _journal(task, kind, **fields):
    entry = {'kind':'task.interrupted','action':kind,'plan_version':task.plan.version}
    for key, value in fields.items():
        if value:
            entry[key] = value
    task.journal.append(entry)

def _correct(task, task_id, instruction, *, clock, timezone, reconcile):
    """A clock and timezone select the affected steps. Without both, do not guess a date."""
    invalidate=set()
    schedule=None
    reset_unverified=True
    if clock is not None and timezone is not None:
        resolution=resolve_when(instruction, clock=clock, timezone=timezone)
        if not resolution.ok:
            raise ValueError('invalid transition')
        schedule=_schedule_change(resolution)
        if schedule:
            reset_unverified=False
            for step in task.plan.steps:
                if step.action in _WRITE_ACTIONS and _arguments_differ(step.arguments, schedule):
                    invalidate.add(step.id)
            invalidate=_with_descendants(task.plan.steps, invalidate)
            for step in task.plan.steps:
                if step.id in invalidate and step.action in _WRITE_ACTIONS and step.status==StepStatus.VERIFIED:
                    reconcile(task_id, step, task.plan.version)
    _handoff_running_writes(task, reconcile)
    _replace_plan(task, task_id, instruction, invalidate=invalidate, schedule=schedule, reset_unverified=reset_unverified)

def _schedule_change(resolution):
    fields={}
    if resolution.date is not None:
        fields["date"]=resolution.date.isoformat()
    if resolution.time is not None:
        clock = resolution.time.strftime("%H:%M")
        fields["time"] = clock
        fields["start_time"] = clock
    if resolution.remind_offset_minutes is not None:
        fields["remind_offset_minutes"]=resolution.remind_offset_minutes
    if fields and resolution.timezone is not None:
        fields["timezone"]=resolution.timezone
    return fields

def _arguments_differ(arguments, schedule):
    return any(arguments.get(key)!=value for key, value in schedule.items())

def _successors(steps, version):
    """A pending copy of each invalidated step, so resume can run the corrected work.

    The invalidated step stays in the plan as a record. Completion ignores it, so
    without this copy a corrected task would look done before the new write ran.
    """
    invalidated = [step for step in steps if step.status == StepStatus.INVALIDATED]
    id_map = {step.id: f"{step.id}-v{version}" for step in invalidated}
    clones = []
    for step in invalidated:
        arguments = dict(step.arguments)
        arguments.pop("idempotency_key", None)
        clones.append(step.model_copy(update={
            "id": id_map[step.id],
            "status": StepStatus.PENDING,
            "depends_on": [id_map.get(dep, dep) for dep in step.depends_on],
            "arguments": arguments,
        }))
    return clones

def _with_descendants(steps, seeds):
    affected=set(seeds)
    changed=True
    while changed:
        changed=False
        for step in steps:
            if step.id in affected:
                continue
            if any(dep in affected for dep in step.depends_on):
                affected.add(step.id)
                changed=True
    return affected

def _replace_plan(task, task_id, instruction, *, invalidate, schedule, reset_unverified):
    version=task.plan.version+1
    steps=[]
    for step in task.plan.steps:
        arguments=dict(step.arguments)
        if step.id in invalidate:
            status=StepStatus.INVALIDATED
            if schedule and step.action in _WRITE_ACTIONS:
                arguments.update(schedule)
        elif step.status==StepStatus.RUNNING:
            status=StepStatus.RUNNING
        elif reset_unverified and step.status!=StepStatus.VERIFIED:
            status=StepStatus.PENDING
        else:
            status=step.status
        steps.append(step.model_copy(update={"plan_version": version, "status": status, "arguments": arguments}))
    steps.extend(_successors(steps, version))
    bind_verify_keys(task_id, steps)
    task.plan=Plan(task_id=task_id, goal=instruction, version=version, steps=steps)
    task.status=TaskStatus.PAUSED
