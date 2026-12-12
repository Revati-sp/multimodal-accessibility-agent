"""WebSocket /ws/session: authenticated, per-task event stream (Gateway and Platform Layer).

Protocol (client -> server, JSON text frames, each <= 4 KiB):
  1. {"type": "auth", "token": "<dev token>"}         FIRST message, within 5 s.
     In AUTH_MODE=optional the token may be null/omitted (shared 'dev-anonymous' user).
  2. {"type": "subscribe", "task_id": "...", "after_event_id": "<optional>"}
     Allowed only for tasks the user owns. The server first replays that task's recent events
     (all of them, or only those after ``after_event_id``), then streams new ones live.
  3. {"type": "unsubscribe", "task_id": "..."}        optional.

Server -> client: ONLY frozen TaskEvent v1.0.0 JSON objects, one per frame. No acks or other
message types, because the frontend validates every frame as a TaskEvent. Every event is
re-validated before sending, events for tasks the connection did not subscribe to are never
sent, and duplicates on one connection are dropped (clients also dedupe by event_id).

Errors close the socket with an application close code:
  4400 bad message   4401 auth failed/missing/timeout   4404 unknown task or not yours
  4429 too many subscriptions   4503 event stream unavailable (no Redis configured)
On reconnect: auth again, subscribe again (optionally with after_event_id), and GET the task
over HTTP to refresh its state.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from .auth import Principal, principal_from_token
from .events import TASK_STREAM_PREFIX, decode, task_stream

log = logging.getLogger(__name__)
router = APIRouter()

AUTH_TIMEOUT_S = 5.0
MAX_MESSAGE_BYTES = 4096
MAX_SUBSCRIPTIONS = 20
READ_BLOCK_MS = 1000
CLOSE_BAD_MESSAGE, CLOSE_AUTH, CLOSE_NOT_FOUND, CLOSE_TOO_MANY, CLOSE_UNAVAILABLE = 4400, 4401, 4404, 4429, 4503


class RedisTaskEventSource:
    """Reads per-task streams written by RedisStreamSink (sync client; call from a thread)."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def history(self, task_id: str) -> list[tuple[str, dict[str, str]]]:
        return list(self.client.xrange(task_stream(task_id)))

    def read(self, cursors: dict[str, str], block_ms: int) -> list[tuple[str, str, dict[str, str]]]:
        reply = self.client.xread({task_stream(t): sid for t, sid in cursors.items()}, block=block_ms)
        out: list[tuple[str, str, dict[str, str]]] = []
        for stream, entries in (reply.items() if isinstance(reply, dict) else (reply or [])):
            if entries and isinstance(entries[0], list) and isinstance(reply, dict):
                entries = entries[0]
            task_id = stream[len(TASK_STREAM_PREFIX):]
            out.extend((task_id, sid, fields) for sid, fields in entries)
        return out


class _Closed(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code, self.reason = code, reason


async def _receive_json(ws: WebSocket) -> dict[str, Any]:
    text = await ws.receive_text()
    if len(text.encode()) > MAX_MESSAGE_BYTES:
        raise _Closed(CLOSE_BAD_MESSAGE, 'message too large')
    try:
        msg = json.loads(text)
    except ValueError as exc:
        raise _Closed(CLOSE_BAD_MESSAGE, 'invalid json') from exc
    if not isinstance(msg, dict) or not isinstance(msg.get('type'), str):
        raise _Closed(CLOSE_BAD_MESSAGE, 'message needs a type')
    return msg


@router.websocket('/ws/session')
async def ws_session(ws: WebSocket) -> None:
    await ws.accept()
    state = ws.app.state
    try:
        user = await _authenticate(ws, state)
        redis_client = getattr(state.platform, 'redis', None)
        if redis_client is None:
            raise _Closed(CLOSE_UNAVAILABLE, 'event stream unavailable; poll the task over HTTP')
        await _Session(ws, user, RedisTaskEventSource(redis_client), state.can_access_task).run()
    except _Closed as closed:
        log.info('ws closed code=%s reason=%s', closed.code, closed.reason)
        try:
            await ws.close(code=closed.code, reason=closed.reason)
        except Exception:                          # client already gone
            pass
    except WebSocketDisconnect:
        pass


async def _authenticate(ws: WebSocket, state: Any) -> Principal:
    try:
        msg = await asyncio.wait_for(_receive_json(ws), AUTH_TIMEOUT_S)
    except asyncio.TimeoutError as exc:
        raise _Closed(CLOSE_AUTH, 'auth message not received in time') from exc
    if msg.get('type') != 'auth':
        raise _Closed(CLOSE_AUTH, 'first message must be auth')
    token = msg.get('token')
    if token is not None and not isinstance(token, str):
        raise _Closed(CLOSE_AUTH, 'token must be a string')
    try:
        return principal_from_token(token or None, state.token_signer, state.auth_settings)
    except HTTPException as exc:
        raise _Closed(CLOSE_AUTH, 'authentication failed') from exc


class _Session:
    def __init__(self, ws: WebSocket, user: Principal, source: RedisTaskEventSource,
                 can_access: Callable[[str, Principal], bool]) -> None:
        self.ws, self.user, self.source, self.can_access = ws, user, source, can_access
        self.cursors: dict[str, str] = {}       # task_id -> last delivered stream id
        self.sent: set[str] = set()             # event ids sent on this connection
        self.send_lock = asyncio.Lock()

    async def run(self) -> None:
        reader = asyncio.create_task(self._read_client())
        pusher = asyncio.create_task(self._push_live())
        done, pending = await asyncio.wait({reader, pusher}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            task.result()                       # re-raise _Closed / WebSocketDisconnect

    # ---- client messages -----------------------------------------------------------------
    async def _read_client(self) -> None:
        while True:
            msg = await _receive_json(self.ws)
            kind, task_id = msg['type'], msg.get('task_id')
            if kind not in ('subscribe', 'unsubscribe') or not isinstance(task_id, str) or not task_id:
                raise _Closed(CLOSE_BAD_MESSAGE, 'expected subscribe/unsubscribe with task_id')
            if kind == 'unsubscribe':
                self.cursors.pop(task_id, None)
                continue
            if not self.can_access(task_id, self.user):
                raise _Closed(CLOSE_NOT_FOUND, 'unknown task')          # same answer for not-yours
            if task_id not in self.cursors and len(self.cursors) >= MAX_SUBSCRIPTIONS:
                raise _Closed(CLOSE_TOO_MANY, 'too many subscriptions')
            after = msg.get('after_event_id')
            await self._replay(task_id, after if isinstance(after, str) else None)

    async def _replay(self, task_id: str, after_event_id: str | None) -> None:
        entries = await asyncio.to_thread(self.source.history, task_id)
        start = 0
        if after_event_id:
            for i, (_, fields) in enumerate(entries):
                if fields.get('event_id') == after_event_id:
                    start = i + 1
                    break                       # not found (trimmed/unknown): replay everything
        for sid, fields in entries[start:]:
            await self._send(task_id, fields)
        self.cursors[task_id] = entries[-1][0] if entries else '0-0'

    # ---- live events ----------------------------------------------------------------------
    async def _push_live(self) -> None:
        while True:
            if not self.cursors:
                await asyncio.sleep(0.1)
                continue
            try:
                entries = await asyncio.to_thread(self.source.read, dict(self.cursors), READ_BLOCK_MS)
            except Exception as exc:               # Redis went away: tell the client to reconnect later
                log.warning('ws event read failed error=%s', type(exc).__name__)
                raise _Closed(CLOSE_UNAVAILABLE, 'event stream unavailable') from exc
            if not entries:
                await asyncio.sleep(0.05)
                continue
            for task_id, sid, fields in entries:
                if task_id not in self.cursors:            # unsubscribed meanwhile
                    continue
                self.cursors[task_id] = sid
                await self._send(task_id, fields)

    async def _send(self, task_id: str, fields: dict[str, str]) -> None:
        try:
            event = decode(fields)
        except ValueError as exc:
            log.warning('ws dropped invalid event reason=%s', exc)
            return
        if event.task_id != task_id or event.event_id in self.sent:
            return
        self.sent.add(event.event_id)
        async with self.send_lock:
            await self.ws.send_text(event.model_dump_json())
