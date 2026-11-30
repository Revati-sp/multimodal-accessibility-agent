"""Mock-first gateway. No live calendar action is wired in this starter."""
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import JSONResponse
from services.gateway.observability import RequestContextMiddleware, configure_logging
from services.gateway.platform import Platform, is_ready
from services.gateway.auth import AuthSettings, Principal, TaskOwnership, current_user, signer_from_env
from shared.schemas import TaskCreate,TaskView,InterruptRequest,ApprovalRequest
from services.orchestrator.core import MemoryTaskStore
from services.model_router.router import choose_provider

configure_logging()

@asynccontextmanager
async def lifespan(app:FastAPI):
    # Connect Postgres/Redis only if configured (DATABASE_URL / REDIS_URL); mock mode needs neither.
    app.state.platform=Platform.from_env()
    app.state.platform.start()
    try:yield
    finally:await app.state.platform.stop()

app=FastAPI(title='AccessPilot Contract-First Starter',version='0.1.0',description='MOCK MODE: no real external actions',lifespan=lifespan)
app.state.platform=Platform.disabled()  # used when the app runs without lifespan (e.g. plain TestClient)
app.add_middleware(RequestContextMiddleware)
app.state.auth_settings=AuthSettings.from_env()
app.state.token_signer=signer_from_env()
ownership=TaskOwnership()
# /ws/session uses the same rule as the HTTP routes: the task must exist and belong to the user.
app.state.can_access_task=lambda task_id,user:store.get(task_id) is not None and ownership.is_owner(task_id,user)
from services.gateway.ws import router as ws_router  # noqa: E402
app.include_router(ws_router)
store=MemoryTaskStore()
@app.get('/health/live')
def live():return {'status':'ok'}
@app.get('/health/ready')
def ready(request:Request):
    components=request.app.state.platform.health()
    ok=is_ready(components)
    # storage stays 'in-memory': tasks still live in the mock store until the durable orchestrator is wired in.
    router=request.app.state.platform.model_router
    body={'status':'ok' if ok else 'degraded','mode':'mock','storage':'in-memory','model':router.mode if router else 'mock','components':components}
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

def _load(task_id:str,user:Principal):
    """Return the task only if it exists AND belongs to this user; otherwise 404 (no existence leak)."""
    obj=store.get(task_id)
    if obj is None or not ownership.is_owner(task_id,user):raise HTTPException(404,'unknown task')
    return obj

@app.post('/api/v1/tasks',response_model=TaskView,status_code=201)
def create(payload:TaskCreate,user:Principal=Depends(current_user)):
    if payload.mode!='mock':raise HTTPException(501,'Live mode not yet implemented; configure adapters before use')
    view=store.create(payload.instruction)
    ownership.record(view.task_id,user.user_id)
    return view
@app.get('/api/v1/tasks/{task_id}',response_model=TaskView)
def get(task_id:str,user:Principal=Depends(current_user)):return _load(task_id,user)
@app.get('/api/v1/tasks/{task_id}/journal')
def journal(task_id:str,user:Principal=Depends(current_user)):return {'task_id':task_id,'journal':_load(task_id,user).journal}
@app.get('/api/v1/tasks/{task_id}/summary')
def summary(task_id:str,user:Principal=Depends(current_user)):
    obj=_load(task_id,user)
    return {'task_id':task_id,'status':obj.status,'plan_version':obj.plan.version,'summary':'Mock task: no external action has executed'}
@app.post('/api/v1/tasks/{task_id}/interrupt',response_model=TaskView)
def interrupt(task_id:str,payload:InterruptRequest,user:Principal=Depends(current_user)):
    _load(task_id,user)
    try:return store.interrupt(task_id,payload.kind,payload.instruction)
    except ValueError as ex:raise HTTPException(409,str(ex)) from ex
@app.post('/api/v1/tasks/{task_id}/confirmations/{step_id}')
def confirm(task_id:str,step_id:str,payload:ApprovalRequest,user:Principal=Depends(current_user)):
    obj=_load(task_id,user)
    if obj.plan.version!=payload.plan_version:raise HTTPException(409,'stale plan version')
    if step_id not in [s.id for s in obj.plan.steps]:raise HTTPException(404,'unknown step')
    raise HTTPException(501,'Approval ledger is not implemented: no action was taken')
@app.get('/api/v1/model-routing-preview')
def routing(role:str='planner',sensitive:bool=False):return choose_provider(role,sensitive=sensitive).__dict__
