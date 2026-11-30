"""MOCK GUI route (B3 baseline). No vision model, no screenshots, no OS control.

Stands in for a future screenshot-grounded GUI agent (P2) so routing and baselines can be
exercised. It "grounds" each target with a seeded, configurable miss rate (an invented number,
NOT a measured model accuracy), then submits the mock calendar form over HTTP. A grounding miss
happens before submit, so it is FAILED with nothing sent. Results from this adapter say nothing
about real GUI-agent performance.
"""
from __future__ import annotations

import random
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from .base import ActionAdapter, AdapterError, ErrorCategory, ReadBack, build_result, outcome_for_error
from .mock_calendar_api import key_note

GROUNDING_TARGETS = ('title_field', 'date_field', 'time_field', 'notes_field', 'save_button')


class MockGuiCalendarAdapter(ActionAdapter):
    route = 'GUI'
    name = 'mock_gui_calendar'

    def __init__(self, client: httpx.Client, *, miss_rate: float = 0.05, seed: int = 0, timeout: float = 5.0):
        if not 0.0 <= miss_rate <= 1.0:
            raise ValueError('miss_rate must be within [0, 1]')
        self.client, self.miss_rate, self.seed, self.timeout = client, miss_rate, seed, timeout

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'mock_calendar' and step.action == 'create_calendar_event'

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        evidence = {'adapter': self.name, 'mock_gui': True, 'miss_rate': self.miss_rate}
        rng = random.Random(f'{self.seed}:{request.idempotency_key}')  # deterministic per trial
        submitted = False
        try:
            for target in GROUNDING_TARGETS:
                if rng.random() < self.miss_rate:
                    raise AdapterError(ErrorCategory.LOCATOR_MISSING, f'mock grounding missed {target}')
            args = request.step.arguments
            form = {'title': args.get('title', ''), 'date': args.get('date', ''),
                    'start_time': args.get('start_time') or '',
                    'notes': key_note(request.idempotency_key, str(args.get('notes', '')))}
            submitted = True
            try:
                r = self.client.post('/calendar/ui/events', content=urlencode(form), timeout=self.timeout,
                                     headers={'content-type': 'application/x-www-form-urlencoded'},
                                     follow_redirects=False)
            except httpx.TimeoutException as exc:
                raise AdapterError(ErrorCategory.TIMEOUT, type(exc).__name__) from exc
            except httpx.HTTPError as exc:
                raise AdapterError(ErrorCategory.INTERNAL, type(exc).__name__) from exc
            if r.status_code == 303:
                saved = parse_qs(urlparse(r.headers.get('location', '')).query).get('saved')
                if saved:
                    return build_result(request, self.route, 'SUCCESS', external_id=saved[0], evidence=evidence)
                raise AdapterError(ErrorCategory.REJECTED, 'form rejected')
            if r.status_code == 502:
                raise AdapterError(ErrorCategory.BROWSER_CRASH, 'no confirmation after submit')
            raise AdapterError(ErrorCategory.INTERNAL, f'http {r.status_code}')
        except AdapterError as err:
            outcome = outcome_for_error(err) if submitted else 'FAILED'
            return build_result(request, self.route, outcome,
                                evidence={**evidence, 'error_category': err.category.value,
                                          'detail': str(err), 'submitted': submitted})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        return ReadBack('UNKNOWN', (), self.name, 'mock GUI has no read path; use the verifier readers')
