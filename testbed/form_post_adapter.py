"""SIMULATED DOM route for the testbed: submits the mock calendar's HTML form over plain HTTP.

This is NOT a browser adapter and NOT Playwright. It exists so the router's API->DOM fallback,
reconciliation and baselines can be exercised offline before the Playwright adapter (Stage 4).
Like a real web form it has no idempotency protection; the key travels in the notes field.
Every result is labelled ``simulated_dom: True`` in its evidence.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from services.execution.adapters.base import (ActionAdapter, AdapterError, ErrorCategory, ReadBack,
                                              build_result, outcome_for_error)
from services.execution.adapters.mock_calendar_api import key_note
from services.verifier.readers import MockCalendarUiReader


class FormPostCalendarAdapter(ActionAdapter):
    route = 'DOM'
    name = 'testbed_form_post_simulated_dom'

    def __init__(self, client: httpx.Client, *, timeout: float = 5.0):
        self.client, self.timeout = client, timeout

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'mock_calendar' and step.action == 'create_calendar_event'

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        evidence = {'adapter': self.name, 'simulated_dom': True}
        args = request.step.arguments
        form = {'title': args.get('title', ''), 'date': args.get('date', ''),
                'start_time': args.get('start_time') or '',
                'notes': key_note(request.idempotency_key, str(args.get('notes', '')))}
        try:
            try:
                r = self.client.post('/calendar/ui/events', content=urlencode(form), timeout=self.timeout,
                                     headers={'content-type': 'application/x-www-form-urlencoded'},
                                     follow_redirects=False)
            except httpx.ConnectError as exc:
                raise AdapterError(ErrorCategory.UNAVAILABLE, type(exc).__name__) from exc
            except httpx.TimeoutException as exc:
                raise AdapterError(ErrorCategory.TIMEOUT, type(exc).__name__) from exc
            if r.status_code == 303:
                query = parse_qs(urlparse(r.headers.get('location', '')).query)
                if 'saved' in query:
                    return build_result(request, self.route, 'SUCCESS', external_id=query['saved'][0],
                                        evidence={**evidence, 'ui_message': 'saved'})
                raise AdapterError(ErrorCategory.REJECTED, 'form rejected')
            if r.status_code == 502:  # page died after submit (S8 stand-in for a browser crash)
                raise AdapterError(ErrorCategory.BROWSER_CRASH, 'no confirmation page after submit')
            raise AdapterError(ErrorCategory.INTERNAL, f'http {r.status_code}')
        except AdapterError as err:
            return build_result(request, self.route, outcome_for_error(err),
                                evidence={**evidence, 'error_category': err.category.value, 'detail': str(err)})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        return MockCalendarUiReader(self.client, timeout=self.timeout).find(idempotency_key=request.idempotency_key)
