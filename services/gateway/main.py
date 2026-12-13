"""Gateway: auth, ownership scoping and delegation to the task store. No planning or execution here.

Task store: the orchestrator's PostgresTaskStore when DATABASE_URL is set (TASK_STORE=memory forces the
in-memory store), otherwise MemoryTaskStore. No live calendar action is wired in.

Dispatch: with AUTO_DISPATCH=1 and an ExecutionService (MOCK testbed), a successful create, approval,
RESUME or CORRECT queues one background ``store.dispatch`` for the task owner (services/gateway/dispatch.py).
The response is the task as accepted, before that dispatch; poll GET or /ws/session for progress.
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import JSONResponse
from services.gateway.observability import RequestContextMiddleware, configure_logging
from services.gateway.platform import Platform, is_ready
from services.gateway.dispatch import dispatch_enabled, dispatch_task
from services.orchestrator.llm_planner import planner_model_from_router
from services.gateway.auth import AuthSettings, Principal, current_user, signer_from_env
from shared.schemas import TaskCreate,TaskView,InterruptRequest,ApprovalRequest
from services.orchestrator.core import MemoryTaskStore
from services.orchestrator.summary import summarize
from services.model_router.router import choose_provider
from services.speech_intent.whisper_transcribe import (
    AudioRejected, RecognizerUnavailable, recognizer_for, transcribe_body, MAX_UPLOAD_BYTES,
)

configure_logging()

def task_store_from_env():
    """The orchestrator's durable store when a database is configured; the in-memory store otherwise."""
    url=os.getenv('DATABASE_URL','').strip()
    if url and os.getenv('TASK_STORE','postgres').strip().lower()!='memory':
        from services.orchestrator.durable import PostgresTaskStore
        return PostgresTaskStore(url)
    return MemoryTaskStore()

def store_kind(store)->str:
    return 'postgres' if type(store).__name__=='PostgresTaskStore' else 'in-memory'

def owner_of(store,task_id:str):
    """Owner recorded by the task store itself (both stores keep it)."""
    owner=getattr(store,'owner',None)
    return owner(task_id) if callable(owner) else store.owners.get(task_id)

@asynccontextmanager
async def lifespan(app:FastAPI):
    # Connect Postgres/Redis only if configured (DATABASE_URL / REDIS_URL); mock mode needs neither.
    app.state.platform=Platform.from_env()
    app.state.task_store=task_store_from_env()
    app.state.platform.start()
    try:yield
    finally:await app.state.platform.stop()

app=FastAPI(title='AccessPilot Contract-First Starter',version='0.1.0',description='MOCK MODE: no real external actions',lifespan=lifespan)
app.state.platform=Platform.disabled()  # used when the app runs without lifespan (e.g. plain TestClient)
app.add_middleware(RequestContextMiddleware)
app.state.auth_settings=AuthSettings.from_env()
app.state.token_signer=signer_from_env()
app.state.task_store=MemoryTaskStore()  # replaced in lifespan when a database is configured
APPROVAL_TTL_S=int(os.getenv('APPROVAL_TTL_S','600'))  # how long a recorded approval stays valid (review with team)

def can_access_task(task_id:str,user:Principal)->bool:
    store=app.state.task_store
    return store.get(task_id) is not None and owner_of(store,task_id)==user.user_id
# /ws/session uses the same rule as the HTTP routes: the task must exist and belong to the user.
app.state.can_access_task=can_access_task
from services.gateway.ws import router as ws_router  # noqa: E402
app.include_router(ws_router)
@app.get('/health/live')
def live():return {'status':'ok'}
@app.get('/health/ready')
def ready(request:Request):
    components=request.app.state.platform.health()
    ok=is_ready(components)
    router=request.app.state.platform.model_router
    body={'status':'ok' if ok else 'degraded','mode':'mock','storage':store_kind(request.app.state.task_store),'model':router.mode if router else 'mock','components':components}
    return JSONResponse(body,status_code=200 if ok else 503)
class DevTokenRequest(BaseModel):
    user_id: str

@app.post('/dev/token')
def dev_token(payload:DevTokenRequest,request:Request):
    """DEV ONLY (APP_ENV=dev): issue a signed token for a test user. Returns 404 otherwise."""
    if not request.app.state.auth_settings.dev_tokens_enabled:raise HTTPException(404,'Not Found')
    try:token=request.app.state.token_signer.issue(payload.user_id)
    except ValueError as ex:raise HTTPException(422,'user_id must be 1-32 chars: a-z, 0-9, _ or -') from ex
    return {'access_token':token,'token_type':'bearer','expires_in':request.app.state.token_signer.ttl_s}

def _store(request:Request):return request.app.state.task_store

def calendar_application(platform)->str|None:
    """Which calendar the configured execution service writes to: the Google TEST calendar when its router
    exists (ACCESSPILOT_LIVE_GOOGLE=1), else the mock calendar. None (no execution service): plan unchanged."""
    service=getattr(platform,'execution_service',None)
    if service is None:return None
    return 'google_calendar' if 'google_calendar' in getattr(service,'routers',{}) else 'mock_calendar'

def _queue_dispatch(request:Request,background:BackgroundTasks,task_id:str,user:Principal,trigger:str)->None:
    """After an accepted change, let the orchestrator dispatch eligible steps (if enabled). The owner's id
    is passed, so approvals bound to another user never match. No-op without an execution service."""
    platform=request.app.state.platform
    if not dispatch_enabled(platform):return
    background.add_task(dispatch_task,request.app.state.task_store,platform.execution_service,task_id,user.user_id,trigger=trigger)

def _load(store,task_id:str,user:Principal):
    """Return the task only if it exists AND belongs to this user; otherwise 404 (no existence leak)."""
    obj=store.get(task_id)
    if obj is None or owner_of(store,task_id)!=user.user_id:raise HTTPException(404,'unknown task')
    return obj

@app.post('/api/v1/speech/transcribe')
async def transcribe_speech(request:Request,user:Principal=Depends(current_user)):
    """Transcribe one clip with local Whisper. Does not create a task, plan, dispatch, or call Google."""
    del user
    declared=request.headers.get('content-length')
    if declared:
        try:n=int(declared)
        except ValueError as ex:raise HTTPException(422,'invalid content length') from ex
        if n>MAX_UPLOAD_BYTES:raise HTTPException(422,'audio is larger than 60 seconds')
    try:
        result=transcribe_body(await request.body(),request.headers.get('content-type',''),recognizer_for(request.app))
    except AudioRejected as ex:raise HTTPException(422,str(ex)) from ex
    except RecognizerUnavailable as ex:raise HTTPException(503,str(ex)) from ex
    return result.model_dump()
@app.post('/api/v1/tasks',response_model=TaskView,status_code=201)
def create(payload:TaskCreate,request:Request,background:BackgroundTasks,user:Principal=Depends(current_user)):
    if payload.mode!='mock':raise HTTPException(501,'Live mode not yet implemented; configure adapters before use')
    # MODEL_MODE=live: the router-backed LLM proposes the plan; planner.generate still validates all of it.
    # Planner/model failure raises before anything is stored, so nothing can be dispatched.
    try:
        model=planner_model_from_router(request.app.state.platform.model_router)
        view=_store(request).create(payload.instruction,user_id=user.user_id,timezone=payload.timezone,model=model,
                                    calendar_application=calendar_application(request.app.state.platform))
    except ValueError as ex:raise HTTPException(422,str(ex)) from ex
    _queue_dispatch(request,background,view.task_id,user,'create')
    return view
@app.get('/api/v1/tasks/{task_id}',response_model=TaskView)
def get(task_id:str,request:Request,user:Principal=Depends(current_user)):return _load(_store(request),task_id,user)
@app.get('/api/v1/tasks/{task_id}/journal')
def journal(task_id:str,request:Request,user:Principal=Depends(current_user)):
    return {'task_id':task_id,'journal':_load(_store(request),task_id,user).journal}
@app.get('/api/v1/tasks/{task_id}/summary')
def summary(task_id:str,request:Request,user:Principal=Depends(current_user)):
    return summarize(_load(_store(request),task_id,user))   # text built only from the record (orchestrator)
@app.post('/api/v1/tasks/{task_id}/interrupt',response_model=TaskView)
def interrupt(task_id:str,payload:InterruptRequest,request:Request,background:BackgroundTasks,user:Principal=Depends(current_user)):
    store=_store(request)
    _load(store,task_id,user)
    try:view=store.interrupt(task_id,payload.kind,payload.instruction)
    except ValueError as ex:raise HTTPException(409,str(ex)) from ex
    # RESUME continues eligible steps. CORRECT leaves the task PAUSED (orchestrator rule), so its dispatch
    # starts nothing until RESUME; verified steps the correction did not touch are not re-run.
    if payload.kind in ('RESUME','CORRECT'):_queue_dispatch(request,background,task_id,user,payload.kind.lower())
    return view
@app.post('/api/v1/tasks/{task_id}/confirmations/{step_id}',response_model=TaskView)
def confirm(task_id:str,step_id:str,payload:ApprovalRequest,request:Request,background:BackgroundTasks,user:Principal=Depends(current_user)):
    """Record an approval/rejection bound to user, task, step, plan version and an expiry.
    The route itself executes nothing. With auto-dispatch on, an approval queues a dispatch, in which
    the orchestrator and execution service re-check the grant (user, step, version, args, expiry)."""
    store=_store(request)
    obj=_load(store,task_id,user)
    if obj.plan.version!=payload.plan_version:raise HTTPException(409,'stale plan version')
    if step_id not in [s.id for s in obj.plan.steps]:raise HTTPException(404,'unknown step')
    expires_at=datetime.now(timezone.utc)+timedelta(seconds=APPROVAL_TTL_S)
    try:view=store.decide(task_id,step_id,approved=payload.approved,user_id=user.user_id,
                          plan_version=payload.plan_version,expires_at=expires_at)
    except ValueError as ex:raise HTTPException(409,str(ex)) from ex
    if payload.approved:_queue_dispatch(request,background,task_id,user,'approval')
    return view
@app.get('/api/v1/model-routing-preview')
def routing(role:str='planner',sensitive:bool=False):return choose_provider(role,sensitive=sensitive).__dict__
