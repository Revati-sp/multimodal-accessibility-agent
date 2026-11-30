"""Mock student portal + mock calendar (REST API and HTML UI) sharing one TestbedState.

MOCK ONLY - not Google Calendar. Run standalone with:
    PYTHONPATH=. uvicorn testbed.app:app --host 127.0.0.1 --port 8100

Routes
  Portal:   GET /portal (HTML), GET /portal/api/assignments (JSON)
  Calendar: GET/POST /calendar/api/events, GET/PATCH/DELETE /calendar/api/events/{id}
            GET /calendar (HTML list + form), POST /calendar/ui/events (form submit)
  Control:  POST /__testbed/reset, GET /__testbed/ground-truth
            Control routes are for the evaluator/harness only. Adapters and the verifier
            must NOT read ground truth; they use the API or UI like a real client would.

REST idempotency mirrors Google Calendar's client-supplied event id: a second POST with the
same ``idempotency_key`` returns 409 with the existing event id. The UI has NO idempotency
protection (like a real web form); the key can only travel inside the notes as
``ap-key:<key>`` so a later read can find it.
"""
from __future__ import annotations

from html import escape
from typing import Any
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .faults import DESCRIPTIONS, Scenario
from .state import TestbedState

ISO_DATE = r'^\d{4}-\d{2}-\d{2}$'
HHMM = r'^\d{2}:\d{2}$'


class EventCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    date: str = Field(pattern=ISO_DATE)
    start_time: str | None = Field(default=None, pattern=HHMM)
    notes: str = Field(default='', max_length=2000)
    idempotency_key: str = Field(min_length=8, max_length=128)


class EventPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    date: str | None = Field(default=None, pattern=ISO_DATE)
    start_time: str | None = Field(default=None, pattern=HHMM)
    notes: str | None = Field(default=None, max_length=2000)


class ResetRequest(BaseModel):
    seed: int = 0
    scenario: Scenario = Scenario.S1


# UI vocabulary; S3/S4 rename everything a brittle selector might depend on.
LABELS = {
    False: {'portal_heading': 'Upcoming assignments', 'course': 'Course', 'assignment': 'Assignment',
            'due': 'Due date', 'time': 'Due time', 'cal_heading': 'My calendar', 'title': 'Title',
            'date': 'Date', 'start': 'Start time', 'notes': 'Notes', 'save': 'Save event',
            'events': 'Saved events'},
    True: {'portal_heading': 'Coursework deadlines', 'course': 'Class', 'assignment': 'Task',
           'due': 'Deadline', 'time': 'Time', 'cal_heading': 'Schedule', 'title': 'Event name',
           'date': 'Day', 'start': 'Starts at', 'notes': 'Details', 'save': 'Add to calendar',
           'events': 'Entries'},
}


def _record_out(record: dict[str, Any]) -> dict[str, Any]:
    return {k: record.get(k) for k in ('id', 'title', 'date', 'start_time', 'notes', 'idempotency_key')}


def create_app(state: TestbedState | None = None) -> FastAPI:
    app = FastAPI(title='AccessPilot mock testbed', version='0.1.0',
                  description='MOCK ONLY: student portal and calendar with seeded fault injection')
    app.state.testbed = state or TestbedState()

    def st() -> TestbedState:
        return app.state.testbed

    def api_guard() -> None:
        if st().faults.api_down:
            raise HTTPException(503, 'calendar API unavailable')

    # ---- portal ----------------------------------------------------------------------
    @app.get('/portal/api/assignments')
    def portal_assignments():
        return {'assignments': [a.__dict__ for a in st().assignments]}

    @app.get('/portal', response_class=HTMLResponse)
    def portal_page():
        s = st(); L = LABELS[s.faults.ui_renamed]
        rows = ''.join(
            f'<tr data-assignment-id="{escape(a.id)}"><td>{escape(a.course)}</td><td>{escape(a.title)}</td>'
            f'<td><time datetime="{a.due_date}">{a.due_date}</time></td><td>{a.due_time}</td></tr>'
            for a in s.assignments)
        body = (f'<main><h1>{L["portal_heading"]}</h1><table><caption>{L["portal_heading"]}</caption>'
                f'<thead><tr><th scope="col">{L["course"]}</th><th scope="col">{L["assignment"]}</th>'
                f'<th scope="col">{L["due"]}</th><th scope="col">{L["time"]}</th></tr></thead>'
                f'<tbody>{rows}</tbody></table></main>')
        return _page('Student portal (mock)', body, s.faults.ui_popup_overlay)

    # ---- calendar REST ---------------------------------------------------------------
    @app.get('/calendar/api/events')
    def list_events(idempotency_key: str | None = None, date: str | None = None):
        api_guard()
        events = st().events.values()
        if idempotency_key:
            events = [e for e in events if e.get('idempotency_key') == idempotency_key]
        if date:
            events = [e for e in events if e.get('date') == date]
        return {'events': [_record_out(e) for e in events]}

    @app.get('/calendar/api/events/{event_id}')
    def get_event(event_id: str):
        api_guard()
        record = st().events.get(event_id)
        if record is None:
            raise HTTPException(404, 'event not found')
        return _record_out(record)

    @app.post('/calendar/api/events', status_code=201)
    def create_event(payload: EventCreate):
        s = st(); f = s.faults
        if f.api_down and not f.api_saves_before_error:
            raise HTTPException(503, 'calendar API unavailable')
        existing = s.find_by_key(payload.idempotency_key)
        if existing:
            if f.api_down:
                raise HTTPException(503, 'calendar API unavailable')
            return JSONResponse({'detail': 'duplicate idempotency_key', 'id': existing[0]['id']}, status_code=409)
        if f.silent_save_failure:
            return {'id': s.fabricate_id(), 'status': 'saved'}
        record = s.create_event(title=payload.title, date=payload.date, start_time=payload.start_time,
                                notes=payload.notes, idempotency_key=payload.idempotency_key, via='API')
        if f.api_down and f.api_saves_before_error:
            raise HTTPException(503, 'calendar API unavailable')  # saved, but caller sees an error
        if f.api_timeout_after_save:
            raise HTTPException(504, 'upstream timeout')  # saved, but caller never sees the result
        return _record_out(record)

    @app.patch('/calendar/api/events/{event_id}')
    def patch_event(event_id: str, payload: EventPatch):
        api_guard()
        if st().faults.silent_save_failure:
            if event_id not in st().events:
                raise HTTPException(404, 'event not found')
            return {'id': event_id, 'status': 'saved'}
        record = st().update_event(event_id, payload.model_dump(exclude_none=True), via='API')
        if record is None:
            raise HTTPException(404, 'event not found')
        return _record_out(record)

    @app.delete('/calendar/api/events/{event_id}', status_code=204)
    def delete_event(event_id: str):
        api_guard()
        if not st().delete_event(event_id, via='API'):
            raise HTTPException(404, 'event not found')

    # ---- calendar UI -----------------------------------------------------------------
    @app.get('/calendar', response_class=HTMLResponse)
    def calendar_page(saved: str | None = None, error: str | None = None):
        s = st(); L = LABELS[s.faults.ui_renamed]
        rows = ''.join(
            f'<li data-event-id="{escape(e["id"])}"><span class="ev-title">{escape(e["title"])}</span> '
            f'<time datetime="{e["date"]}">{e["date"]}</time> '
            f'<span class="ev-time">{escape(e.get("start_time") or "")}</span> '
            f'<span class="ev-notes">{escape(e.get("notes") or "")}</span></li>'
            for e in s.events.values())
        status = ''
        if saved:
            status = f'<p role="status">Saved event {escape(saved)}</p>'
        elif error:
            status = f'<p role="alert">{escape(error)}</p>'
        body = (f'<main><h1>{L["cal_heading"]}</h1>{status}'
                f'<form method="post" action="/calendar/ui/events" aria-label="New event">'
                f'<label for="f-title">{L["title"]}</label><input id="f-title" name="title" required>'
                f'<label for="f-date">{L["date"]}</label><input id="f-date" name="date" type="date" required>'
                f'<label for="f-start">{L["start"]}</label><input id="f-start" name="start_time" type="time">'
                f'<label for="f-notes">{L["notes"]}</label><textarea id="f-notes" name="notes"></textarea>'
                f'<button type="submit">{L["save"]}</button></form>'
                f'<section aria-labelledby="ev-h"><h2 id="ev-h">{L["events"]}</h2><ul>{rows}</ul></section></main>')
        return _page('Calendar (mock)', body, s.faults.ui_popup_overlay)

    @app.post('/calendar/ui/events')
    async def calendar_form_submit(request: Request):
        s = st(); f = s.faults
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode(), keep_blank_values=True).items()}
        try:
            data = EventCreate(title=form.get('title', ''), date=form.get('date', ''),
                               start_time=form.get('start_time') or None, notes=form.get('notes', ''),
                               idempotency_key='ui-no-key')  # placeholder: UI path has no key field
        except Exception:
            return RedirectResponse('/calendar?error=' + quote('Please fill in a valid title and date'), 303)
        if f.silent_save_failure:
            return RedirectResponse(f'/calendar?saved={s.fabricate_id()}', 303)
        record = s.create_event(title=data.title, date=data.date, start_time=data.start_time,
                                notes=data.notes, idempotency_key=None, via='UI')
        if f.ui_crash_after_submit:
            return HTMLResponse('', status_code=502)  # saved, but the page never renders a confirmation
        return RedirectResponse(f'/calendar?saved={record["id"]}', 303)

    # ---- evaluator control (not for adapters) ----------------------------------------
    @app.post('/__testbed/reset')
    def reset(payload: ResetRequest):
        st().reset(payload.seed, payload.scenario)
        return {'seed': payload.seed, 'scenario': payload.scenario.value,
                'description': DESCRIPTIONS[payload.scenario]}

    @app.get('/__testbed/ground-truth')
    def ground_truth():
        return st().ground_truth()

    return app


_OVERLAY = ('<div id="promo-overlay" role="dialog" aria-modal="true" aria-labelledby="promo-h" '
            'style="position:fixed;inset:0;background:rgba(0,0,0,.6);display:flex;align-items:center;'
            'justify-content:center;z-index:10"><div style="background:#fff;padding:1rem">'
            '<h2 id="promo-h">New features available</h2>'
            '<button type="button" onclick="document.getElementById(\'promo-overlay\').remove()">Dismiss</button>'
            '</div></div>')


def _page(title: str, body: str, overlay: bool) -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'</head><body>{body}{_OVERLAY if overlay else ""}</body></html>')


app = create_app()
