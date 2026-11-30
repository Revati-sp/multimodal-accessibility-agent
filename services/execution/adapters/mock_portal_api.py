"""API-route adapter for reading deadlines from the offline mock student portal. MOCK ONLY, T0 read."""
from __future__ import annotations

import httpx

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from .base import ActionAdapter, ReadBack, build_result


class MockPortalApiAdapter(ActionAdapter):
    route = 'API'
    name = 'mock_portal_api'

    def __init__(self, client: httpx.Client, *, timeout: float = 5.0):
        self.client, self.timeout = client, timeout

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'student_portal' and step.action == 'read_deadline'

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        args = request.step.arguments
        evidence = {'adapter': self.name}
        try:
            r = self.client.get('/portal/api/assignments', timeout=self.timeout)
        except httpx.HTTPError as exc:
            return build_result(request, self.route, 'FAILED', evidence={**evidence, 'error': type(exc).__name__})
        if r.status_code != 200:
            return build_result(request, self.route, 'FAILED', evidence={**evidence, 'http_status': r.status_code})
        items = r.json().get('assignments', [])
        if args.get('assignment_id'):
            items = [a for a in items if a['id'] == args['assignment_id']]
        for field in ('course', 'title'):
            if args.get(field):
                items = [a for a in items if a[field].lower() == str(args[field]).lower()]
        if len(items) != 1:
            # Ambiguous or missing: never guess a deadline.
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'reason': 'ambiguous' if items else 'not_found',
                                          'candidates': len(items)})
        return build_result(request, self.route, 'SUCCESS', external_id=items[0]['id'],
                            evidence={**evidence, 'assignment': items[0]})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        return ReadBack('UNKNOWN', (), self.name, 'read-only adapter: nothing to read back')
