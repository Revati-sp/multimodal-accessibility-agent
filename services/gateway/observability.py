"""Request IDs and log-safe access logging for the gateway (Gateway and Platform Layer).

Every request gets a correlation id: the caller's ``X-Request-ID`` if it is a short safe token,
otherwise a new UUID. It is returned in the response header and available to code via
``current_request_id()``, so services can stamp it on their own logs.

The access log records ONLY method, route path, status, duration and request id. It never logs
query strings (tokens can appear there), headers (Authorization), or bodies (instructions,
page content).
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from contextvars import ContextVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = 'x-request-id'
_SAFE_ID = re.compile(r'^[A-Za-z0-9._-]{8,64}$')
_request_id: ContextVar[str | None] = ContextVar('request_id', default=None)

access_log = logging.getLogger('accesspilot.access')

_GATEWAY_LOGGERS = ('accesspilot', 'services.gateway')
_HANDLER_NAME = 'accesspilot-stderr'


def configure_logging(level: str | None = None) -> None:
    """Send gateway logs to stderr (uvicorn only configures its own loggers).

    Idempotent: calling it again does not add a second handler. LOG_LEVEL env overrides INFO.
    Log records still propagate, so pytest's caplog sees them.
    """
    import os
    import sys

    level = (level or os.getenv('LOG_LEVEL', 'INFO')).upper()
    for name in _GATEWAY_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if not any(getattr(h, 'name', None) == _HANDLER_NAME for h in logger.handlers):
            handler = logging.StreamHandler(sys.stderr)
            handler.set_name(_HANDLER_NAME)
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
            logger.addHandler(handler)


def current_request_id() -> str | None:
    return _request_id.get()


def choose_request_id(incoming: str | None) -> str:
    if incoming and _SAFE_ID.fullmatch(incoming):
        return incoming
    return str(uuid.uuid4())


class RequestContextMiddleware:
    """Pure ASGI middleware (works for HTTP and WebSocket scopes)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        headers = {k.decode('latin-1').lower(): v.decode('latin-1') for k, v in scope.get('headers', [])}
        rid = choose_request_id(headers.get(REQUEST_ID_HEADER))
        token = _request_id.set(rid)
        started = time.perf_counter()
        status = {'code': 0}

        async def send_with_id(message: Message) -> None:
            if message['type'] == 'http.response.start':
                status['code'] = message['status']
                message.setdefault('headers', [])
                message['headers'] = [*message['headers'], (REQUEST_ID_HEADER.encode(), rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            status['code'] = status['code'] or 500
            raise
        finally:
            route = scope.get('route')
            path = getattr(route, 'path', None) or scope.get('path', '')   # template, e.g. /api/v1/tasks/{task_id}
            access_log.info('%s %s %s %.1fms request_id=%s',
                            scope.get('method', 'WS'), path, status['code'],
                            (time.perf_counter() - started) * 1000, rid)
            _request_id.reset(token)
