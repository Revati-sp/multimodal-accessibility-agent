"""Mock-first gateway. No live calendar action is wired in this starter."""
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from services.gateway.observability import RequestContextMiddleware, configure_logging
from services.gateway.platform import Platform, is_ready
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
store=MemoryTaskStore()
@app.get('/health/live')
def live():return {'status':'ok'}
@app.get('/health/ready')
def ready(request:Request):
    components=request.app.state.platform.health()
    ok=is_ready(components)
    # storage stays 'in-memory': tasks still live in the mock store until the durable orchestrator is wired in.
    body={'status':'ok' if ok else 'degraded','mode':'mock','storage':'in-memory','model':'mock','components':components}
    return JSONResponse(body,status_code=200 if ok else 503)
@app.post('/api/v1/tasks',response_model=TaskView,status_code=201)
def create(payload:TaskCreate):
    if payload.mode!='mock':raise HTTPException(501,'Live mode not yet implemented; configure adapters before use')
    return store.create(payload.instruction)
@app.get('/api/v1/tasks/{task_id}',response_model=TaskView)
def get(task_id:str):
    obj=store.get(task_id)
    if obj is None:raise HTTPException(404,'unknown task')
    return obj
@app.get('/api/v1/tasks/{task_id}/journal')
def journal(task_id:str):return {'task_id':task_id,'journal':get(task_id).journal}
@app.get('/api/v1/tasks/{task_id}/summary')
def summary(task_id:str):
    obj=get(task_id)
    return {'task_id':task_id,'status':obj.status,'plan_version':obj.plan.version,'summary':'Mock task: no external action has executed'}
@app.post('/api/v1/tasks/{task_id}/interrupt',response_model=TaskView)
def interrupt(task_id:str,payload:InterruptRequest):
    get(task_id)
    try:return store.interrupt(task_id,payload.kind,payload.instruction)
    except ValueError as ex:raise HTTPException(409,str(ex)) from ex
@app.post('/api/v1/tasks/{task_id}/confirmations/{step_id}')
def confirm(task_id:str,step_id:str,payload:ApprovalRequest):
    obj=get(task_id)
    if obj.plan.version!=payload.plan_version:raise HTTPException(409,'stale plan version')
    if step_id not in [s.id for s in obj.plan.steps]:raise HTTPException(404,'unknown step')
    raise HTTPException(501,'Approval ledger is not implemented: no action was taken')
@app.get('/api/v1/model-routing-preview')
def routing(role:str='planner',sensitive:bool=False):return choose_provider(role,sensitive=sensitive).__dict__
