"""API-route adapter for the offline mock calendar REST API (testbed/app.py). MOCK ONLY.

The Google Calendar adapter (Stage 6) will implement the same ActionAdapter interface.
Writes are sent exactly once per call; this adapter never retries internally.
"""
from __future__ import annotations

from typing import Any

import httpx

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from .base import (ActionAdapter, AdapterError, CompensationResult, ErrorCategory, ReadBack,
                   build_result, outcome_for_error)

KEY_NOTE_PREFIX = 'ap-key:'
_FIELDS = ('title', 'date', 'start_time')


def key_note(idempotency_key: str, notes: str = '') -> str:
    """Notes text carrying the idempotency key so any read path (API or UI) can find the event."""
    marker = f'{KEY_NOTE_PREFIX}{idempotency_key}'
    return f'{notes} {marker}'.strip() if notes else marker


def classify_http_status(status: int) -> ErrorCategory:
    if status == 503:
        return ErrorCategory.UNAVAILABLE
    if status in (408, 504):
        return ErrorCategory.TIMEOUT
    if 400 <= status < 500:
        return ErrorCategory.REJECTED
    return ErrorCategory.INTERNAL  # other 5xx: server may have partially processed


class MockCalendarApiAdapter(ActionAdapter):
    route = 'API'
    name = 'mock_calendar_api'
    native_idempotency = True  # testbed REST returns 409 for a reused idempotency_key

    def __init__(self, client: httpx.Client, *, timeout: float = 5.0):
        self.client, self.timeout = client, timeout

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'mock_calendar' and step.action in (
            'create_calendar_event', 'update_calendar_event', 'read_calendar_event')

    # ---- execute -------------------------------------------------------------------
    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        action = request.step.action
        try:
            if action == 'create_calendar_event':
                return self._create(request)
            if action == 'update_calendar_event':
                return self._update(request)
            if action == 'read_calendar_event':
                return self._read(request)
            raise AdapterError(ErrorCategory.UNSUPPORTED, f'{action} not supported')
        except AdapterError as err:
            return build_result(request, self.route, outcome_for_error(err),
                                evidence={'adapter': self.name, 'error_category': err.category.value,
                                          'detail': str(err)})

    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            return self.client.request(method, url, timeout=self.timeout, **kw)
        except httpx.ConnectError as exc:  # never reached the server: nothing was sent
            raise AdapterError(ErrorCategory.UNAVAILABLE, type(exc).__name__) from exc
        except httpx.TimeoutException as exc:  # sent, reply lost: effect unknown
            raise AdapterError(ErrorCategory.TIMEOUT, type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise AdapterError(ErrorCategory.INTERNAL, type(exc).__name__) from exc

    def _create(self, request: ExecutionRequest) -> ExecutionResult:
        args = request.step.arguments
        body = {'title': args.get('title'), 'date': args.get('date'), 'start_time': args.get('start_time'),
                'notes': key_note(request.idempotency_key, str(args.get('notes', ''))),
                'idempotency_key': request.idempotency_key}
        r = self._send('POST', '/calendar/api/events', json=body)
        evidence = {'adapter': self.name, 'http_status': r.status_code}
        if r.status_code == 201:
            return build_result(request, self.route, 'SUCCESS', external_id=r.json().get('id'), evidence=evidence)
        if r.status_code == 409:  # same logical write already applied
            return build_result(request, self.route, 'SUCCESS', external_id=r.json().get('id'),
                                evidence={**evidence, 'idempotent_replay': True})
        raise AdapterError(classify_http_status(r.status_code), f'http {r.status_code}')

    def _update(self, request: ExecutionRequest) -> ExecutionResult:
        args = request.step.arguments
        event_id = args.get('event_id')
        if not event_id:
            raise AdapterError(ErrorCategory.REJECTED, 'update needs event_id')
        before = self._get(event_id)  # captured for scoped compensation
        changes = {k: args[k] for k in _FIELDS if args.get(k)}
        r = self._send('PATCH', f'/calendar/api/events/{event_id}', json=changes)
        if r.status_code == 200:
            return build_result(request, self.route, 'SUCCESS', external_id=event_id,
                                evidence={'adapter': self.name, 'http_status': 200,
                                          'before': {k: before.get(k) for k in _FIELDS} if before else None})
        raise AdapterError(classify_http_status(r.status_code), f'http {r.status_code}')

    def _read(self, request: ExecutionRequest) -> ExecutionResult:
        event_id = request.step.arguments.get('event_id')
        if not event_id:
            raise AdapterError(ErrorCategory.REJECTED, 'read needs event_id')
        record = self._get(event_id)
        if record is None:
            raise AdapterError(ErrorCategory.REJECTED, 'event not found')
        return build_result(request, self.route, 'SUCCESS', external_id=event_id,
                            evidence={'adapter': self.name, 'record': {k: record.get(k) for k in ('id', *_FIELDS)}})

    def _get(self, event_id: str) -> dict[str, Any] | None:
        r = self._send('GET', f'/calendar/api/events/{event_id}')
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        raise AdapterError(classify_http_status(r.status_code), f'http {r.status_code}')

    # ---- read-back -----------------------------------------------------------------
    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        from services.verifier.readers import MockCalendarRestReader  # local: avoid import cycle
        reader = MockCalendarRestReader(self.client, timeout=self.timeout)
        if request.step.action == 'update_calendar_event':
            return reader.find(external_id=external_id or request.step.arguments.get('event_id'))
        return reader.find(idempotency_key=request.idempotency_key)

    # ---- scoped compensation -------------------------------------------------------
    def compensate(self, request: ExecutionRequest, execution: ExecutionResult) -> CompensationResult:
        """Undo only what this logical write did; never touches other events."""
        try:
            if request.step.action == 'create_calendar_event':
                read = self.read_back(request)
                if read.status != 'FOUND' or len(read.records) != 1:
                    return CompensationResult(False, None, detail=f'not compensating: read-back {read.status} '
                                                                   f'with {len(read.records)} record(s)')
                record = read.records[0]
                if record.get('idempotency_key') != request.idempotency_key:
                    return CompensationResult(False, None, detail='record does not belong to this write')
                r = self._send('DELETE', f'/calendar/api/events/{record["id"]}')
                after = self.read_back(request)
                return CompensationResult(True, after.status == 'ABSENT' if r.status_code == 204 else None,
                                          before={k: record.get(k) for k in ('id', *_FIELDS)},
                                          after=None if after.status == 'ABSENT' else {'read_back': after.status},
                                          detail=f'delete http {r.status_code}; read-back {after.status}')
            if request.step.action == 'update_calendar_event':
                before = execution.evidence.get('before')
                event_id = execution.external_id
                if not before or not event_id:
                    return CompensationResult(False, None, detail='no before-state captured; cannot restore')
                current = self._get(event_id)
                r = self._send('PATCH', f'/calendar/api/events/{event_id}',
                               json={k: v for k, v in before.items() if v is not None})
                after = self._get(event_id)
                restored = after is not None and all(after.get(k) == v for k, v in before.items() if v is not None)
                return CompensationResult(True, restored if r.status_code == 200 else None,
                                          before={k: (current or {}).get(k) for k in _FIELDS},
                                          after={k: (after or {}).get(k) for k in _FIELDS},
                                          detail=f'restore http {r.status_code}')
        except AdapterError as err:
            return CompensationResult(True, None, detail=f'compensation outcome unknown: {err.category.value}')
        return CompensationResult(False, None, detail=f'{request.step.action} has no compensation')
