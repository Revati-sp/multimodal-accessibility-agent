"""Google Calendar API adapter for a DEDICATED TEST calendar (official Calendar API v3).

LIVE use is opt-in only (``ACCESSPILOT_LIVE_GOOGLE=1``) and never runs in CI. Unit tests use an
in-memory fake of the API client. Setup: docs/google-calendar-setup.md.

Safety guards:
  * refuses ``primary`` and requires an explicit calendar id;
  * on connect, refuses any calendar whose name lacks ``calendar_name_marker`` ("AccessPilot Test");
  * OAuth client secret and token are read from paths OUTSIDE the repository (refused otherwise);
    the token file is written with 0600 permissions;
  * least scope that allows event writes: ``calendar.events``;
  * client-library retries disabled (``num_retries=0``); every write is sent at most once per call.

Idempotency: the Google event id is derived deterministically from the idempotency key
(base32hex, as the API requires), so a resend of the same logical write is rejected by Google
with 409 instead of creating a duplicate. The key is also stored in
``extendedProperties.private.accesspilot_key`` so the reader can look the write up independently.
Note: Google keeps deleted (cancelled) event ids reserved, so a compensated create cannot be
recreated with the same key; that surfaces as REJECTED, never as a silent duplicate.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from .base import (ActionAdapter, AdapterError, CompensationResult, ErrorCategory, ReadBack, build_result,
                   outcome_for_error)

SCOPES = ('https://www.googleapis.com/auth/calendar.events', 'https://www.googleapis.com/auth/calendar.readonly')
KEY_PROPERTY = 'accesspilot_key'
REPO_ROOT = Path(__file__).resolve().parents[3]
_FIELDS = ('title', 'date', 'start_time')


def live_google_enabled() -> bool:
    return os.getenv('ACCESSPILOT_LIVE_GOOGLE') == '1'


def event_id_for_key(idempotency_key: str) -> str:
    """Deterministic, API-valid event id (chars 0-9a-v, length 5-1024) for one logical write."""
    digest = hashlib.sha256(idempotency_key.encode()).digest()
    return 'ap' + base64.b32hexencode(digest).decode().rstrip('=').lower()


@dataclass(frozen=True)
class GoogleCalendarConfig:
    calendar_id: str
    timezone: str = 'America/Los_Angeles'
    event_minutes: int = 30
    calendar_name_marker: str = 'AccessPilot Test'
    credentials_path: Path | None = None
    token_path: Path = Path.home() / '.config' / 'accesspilot' / 'google-token.json'
    timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.calendar_id or self.calendar_id.strip().lower() == 'primary':
            raise ValueError('a dedicated test calendar id is required; "primary" is refused')
        ZoneInfo(self.timezone)  # validates the timezone name
        for p in (self.credentials_path, self.token_path):
            if p is not None and _inside_repo(Path(p)):
                raise ValueError(f'{p} is inside the repository; keep OAuth secrets outside it')

    @classmethod
    def from_env(cls) -> 'GoogleCalendarConfig':
        cal = os.getenv('ACCESSPILOT_GOOGLE_CALENDAR_ID', '')
        creds = os.getenv('GOOGLE_CALENDAR_CREDENTIALS_PATH')
        token = os.getenv('GOOGLE_CALENDAR_TOKEN_PATH')
        kwargs: dict[str, Any] = {'calendar_id': cal,
                                  'credentials_path': Path(creds).expanduser() if creds else None}
        if token:
            kwargs['token_path'] = Path(token).expanduser()
        if os.getenv('ACCESSPILOT_TIMEZONE'):
            kwargs['timezone'] = os.environ['ACCESSPILOT_TIMEZONE']
        return cls(**kwargs)


def _inside_repo(path: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


# ---- connection (live only) ------------------------------------------------------------

def load_credentials(config: GoogleCalendarConfig, *, interactive: bool = False):
    """Load the stored OAuth token; with ``interactive=True`` run the browser consent flow once."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if config.token_path.exists():
        creds = Credentials.from_authorized_user_file(str(config.token_path), list(SCOPES))
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    elif interactive:
        if not config.credentials_path or not Path(config.credentials_path).exists():
            raise FileNotFoundError('GOOGLE_CALENDAR_CREDENTIALS_PATH must point to the OAuth client JSON')
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(config.credentials_path), list(SCOPES))
        creds = flow.run_local_server(host='127.0.0.1', port=0, open_browser=True)
    else:
        raise PermissionError('no valid Google token; run: python -m services.execution.adapters.google_calendar auth')
    config.token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(config.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as fh:
        fh.write(creds.to_json())
    return creds


def build_service(config: GoogleCalendarConfig, credentials):
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build

    http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=config.timeout_s))
    return build('calendar', 'v3', http=http, cache_discovery=False)


def assert_test_calendar(service, config: GoogleCalendarConfig) -> dict[str, Any]:
    """Refuse to operate on a calendar that is not visibly marked as the AccessPilot test calendar."""
    meta = service.calendars().get(calendarId=config.calendar_id).execute(num_retries=0)
    if config.calendar_name_marker.lower() not in str(meta.get('summary', '')).lower():
        raise PermissionError(f'calendar name must contain {config.calendar_name_marker!r}; refusing to write')
    return {'id': meta.get('id'), 'summary': meta.get('summary'), 'timeZone': meta.get('timeZone')}


# ---- shared helpers --------------------------------------------------------------------

def _call(request) -> dict[str, Any]:
    """Execute once; map transport/API errors to categories. Never retries."""
    import httplib2
    from googleapiclient.errors import HttpError

    try:
        return request.execute(num_retries=0) or {}
    except HttpError as exc:
        status = int(getattr(exc.resp, 'status', 0) or 0)
        raise _GoogleHttpError(status, _http_category(status)) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise AdapterError(ErrorCategory.TIMEOUT, type(exc).__name__) from exc
    except (httplib2.ServerNotFoundError, ConnectionRefusedError) as exc:  # never reached Google
        raise AdapterError(ErrorCategory.UNAVAILABLE, type(exc).__name__) from exc
    except (httplib2.HttpLib2Error, ConnectionError, OSError) as exc:  # may have been sent
        raise AdapterError(ErrorCategory.INTERNAL, type(exc).__name__) from exc


class _GoogleHttpError(AdapterError):
    def __init__(self, status: int, category: ErrorCategory):
        super().__init__(category, f'google http {status}')
        self.status = status


def _http_category(status: int) -> ErrorCategory:
    if status in (401, 403):
        return ErrorCategory.NOT_AUTHORIZED
    if status in (408, 504):
        return ErrorCategory.TIMEOUT
    if status in (429, 503):
        return ErrorCategory.UNAVAILABLE
    if 400 <= status < 500:
        return ErrorCategory.REJECTED
    return ErrorCategory.INTERNAL  # other 5xx: may have been applied


def normalize_event(event: dict[str, Any], tz: str) -> dict[str, Any]:
    """Google event -> verifier record (id, title, date, start_time, idempotency_key)."""
    start = event.get('start', {})
    if 'dateTime' in start:
        local = datetime.fromisoformat(start['dateTime'].replace('Z', '+00:00')).astimezone(ZoneInfo(tz))
        day, hhmm = local.date().isoformat(), local.strftime('%H:%M')
    else:
        day, hhmm = start.get('date'), None
    return {'id': event.get('id'), 'title': event.get('summary'), 'date': day, 'start_time': hhmm,
            'status': event.get('status'),
            'idempotency_key': event.get('extendedProperties', {}).get('private', {}).get(KEY_PROPERTY)}


def event_body(args: dict[str, Any], config: GoogleCalendarConfig) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if args.get('title'):
        body['summary'] = str(args['title'])
    if args.get('date'):
        day = date_cls.fromisoformat(str(args['date']))
        if args.get('start_time'):
            start = datetime.combine(day, datetime.strptime(str(args['start_time']), '%H:%M').time())
            end = start + timedelta(minutes=config.event_minutes)
            body['start'] = {'dateTime': start.isoformat(timespec='seconds'), 'timeZone': config.timezone}
            body['end'] = {'dateTime': end.isoformat(timespec='seconds'), 'timeZone': config.timezone}
        else:
            body['start'] = {'date': day.isoformat()}
            body['end'] = {'date': (day + timedelta(days=1)).isoformat()}
    if args.get('remind_minutes_before') is not None:
        body['reminders'] = {'useDefault': False,
                             'overrides': [{'method': 'popup', 'minutes': int(args['remind_minutes_before'])}]}
    return body


# ---- reader ----------------------------------------------------------------------------

class GoogleCalendarReader:
    """Independent read path: looks writes up by the private key property or by event id."""

    source = 'google_calendar_api'
    authoritative_for_absence = True

    def __init__(self, service, config: GoogleCalendarConfig):
        self.service, self.config = service, config

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        events = self.service.events()
        try:
            if idempotency_key:
                resp = _call(events.list(calendarId=self.config.calendar_id, showDeleted=False, maxResults=10,
                                         privateExtendedProperty=f'{KEY_PROPERTY}={idempotency_key}',
                                         timeZone=self.config.timezone))
                records = tuple(normalize_event(e, self.config.timezone) for e in resp.get('items', [])
                                if e.get('status') != 'cancelled')
                return ReadBack('FOUND' if records else 'ABSENT', records, self.source)
            if external_id:
                try:
                    event = _call(events.get(calendarId=self.config.calendar_id, eventId=external_id,
                                             timeZone=self.config.timezone))
                except _GoogleHttpError as err:
                    if err.status in (404, 410):
                        return ReadBack('ABSENT', (), self.source)
                    raise
                if event.get('status') == 'cancelled':
                    return ReadBack('ABSENT', (), self.source, 'cancelled')
                return ReadBack('FOUND', (normalize_event(event, self.config.timezone),), self.source)
            return ReadBack('UNKNOWN', (), self.source, 'no lookup key')
        except AdapterError as err:
            return ReadBack('UNKNOWN', (), self.source, err.category.value)


# ---- adapter ---------------------------------------------------------------------------

class GoogleCalendarApiAdapter(ActionAdapter):
    route = 'API'
    name = 'google_calendar_api'
    native_idempotency = True  # deterministic event id -> Google returns 409 on a resend

    def __init__(self, service, config: GoogleCalendarConfig):
        self.service, self.config = service, config

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'google_calendar' and step.action in (
            'create_calendar_event', 'update_calendar_event', 'read_calendar_event')

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        evidence: dict[str, Any] = {'adapter': self.name, 'calendar': 'configured_test_calendar'}
        try:
            action = request.step.action
            if action == 'create_calendar_event':
                return self._create(request, evidence)
            if action == 'update_calendar_event':
                return self._update(request, evidence)
            if action == 'read_calendar_event':
                return self._read(request, evidence)
            raise AdapterError(ErrorCategory.UNSUPPORTED, action)
        except AdapterError as err:
            extra = {'http_status': err.status} if isinstance(err, _GoogleHttpError) else {}
            return build_result(request, self.route, outcome_for_error(err),
                                evidence={**evidence, **extra, 'error_category': err.category.value,
                                          'detail': str(err)})
        except ValueError as exc:  # malformed date/time arguments: nothing sent
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'error_category': ErrorCategory.REJECTED.value,
                                          'detail': f'invalid arguments: {exc}'})

    def _create(self, request: ExecutionRequest, evidence: dict[str, Any]) -> ExecutionResult:
        body = event_body(request.step.arguments, self.config)
        if 'summary' not in body or 'start' not in body:
            raise AdapterError(ErrorCategory.REJECTED, 'create needs title and date')
        event_id = event_id_for_key(request.idempotency_key)
        body.update({'id': event_id,
                     'extendedProperties': {'private': {KEY_PROPERTY: request.idempotency_key}}})
        events = self.service.events()
        try:
            created = _call(events.insert(calendarId=self.config.calendar_id, body=body))
            return build_result(request, self.route, 'SUCCESS', external_id=created.get('id', event_id),
                                evidence={**evidence, 'http_status': 200})
        except _GoogleHttpError as err:
            if err.status != 409:
                raise
        # 409: this id exists. Same logical write already applied, unless it was deleted.
        existing = _call(events.get(calendarId=self.config.calendar_id, eventId=event_id))
        if existing.get('status') == 'cancelled':
            raise AdapterError(ErrorCategory.REJECTED, 'event id reserved by a deleted event; use a new logical write')
        return build_result(request, self.route, 'SUCCESS', external_id=event_id,
                            evidence={**evidence, 'http_status': 409, 'idempotent_replay': True})

    def _update(self, request: ExecutionRequest, evidence: dict[str, Any]) -> ExecutionResult:
        args = request.step.arguments
        event_id = args.get('event_id')
        if not event_id:
            raise AdapterError(ErrorCategory.REJECTED, 'update needs event_id')
        events = self.service.events()
        before_raw = _call(events.get(calendarId=self.config.calendar_id, eventId=event_id,
                                      timeZone=self.config.timezone))
        before = normalize_event(before_raw, self.config.timezone)
        changes = dict(args)
        if changes.get('start_time') and not changes.get('date'):
            changes['date'] = before['date']  # time change keeps the existing day
        body = event_body(changes, self.config)
        if not body:
            raise AdapterError(ErrorCategory.REJECTED, 'update changes nothing')
        _call(events.patch(calendarId=self.config.calendar_id, eventId=event_id, body=body))
        return build_result(request, self.route, 'SUCCESS', external_id=event_id,
                            evidence={**evidence, 'before': {k: before.get(k) for k in _FIELDS}})

    def _read(self, request: ExecutionRequest, evidence: dict[str, Any]) -> ExecutionResult:
        event_id = request.step.arguments.get('event_id')
        if not event_id:
            raise AdapterError(ErrorCategory.REJECTED, 'read needs event_id')
        rec = normalize_event(_call(self.service.events().get(calendarId=self.config.calendar_id, eventId=event_id,
                                                              timeZone=self.config.timezone)), self.config.timezone)
        return build_result(request, self.route, 'SUCCESS', external_id=event_id,
                            evidence={**evidence, 'record': {k: rec.get(k) for k in ('id', *_FIELDS)}})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        reader = GoogleCalendarReader(self.service, self.config)
        if request.step.action == 'update_calendar_event':
            return reader.find(external_id=external_id or request.step.arguments.get('event_id'))
        return reader.find(idempotency_key=request.idempotency_key)

    def compensate(self, request: ExecutionRequest, execution: ExecutionResult) -> CompensationResult:
        """Scoped undo on the test calendar only: delete our own created event, or restore an update."""
        events = self.service.events()
        try:
            if request.step.action == 'create_calendar_event':
                read = self.read_back(request)
                if read.status != 'FOUND' or len(read.records) != 1:
                    return CompensationResult(False, None, detail=f'not compensating: read-back {read.status}')
                record = read.records[0]
                if record.get('idempotency_key') != request.idempotency_key:
                    return CompensationResult(False, None, detail='record does not belong to this write')
                _call(events.delete(calendarId=self.config.calendar_id, eventId=record['id']))
                after = self.read_back(request)
                return CompensationResult(True, after.status == 'ABSENT' or None,
                                          before={k: record.get(k) for k in ('id', *_FIELDS)},
                                          after=None if after.status == 'ABSENT' else {'read_back': after.status},
                                          detail=f'deleted; read-back {after.status}')
            if request.step.action == 'update_calendar_event':
                before, event_id = execution.evidence.get('before'), execution.external_id
                if not before or not event_id:
                    return CompensationResult(False, None, detail='no before-state captured; cannot restore')
                _call(events.patch(calendarId=self.config.calendar_id, eventId=event_id,
                                   body=event_body(before, self.config)))
                after = GoogleCalendarReader(self.service, self.config).find(external_id=event_id)
                rec = after.records[0] if after.status == 'FOUND' else {}
                restored = all(rec.get(k) == v for k, v in before.items() if v is not None) if rec else None
                return CompensationResult(True, restored, before=before,
                                          after={k: rec.get(k) for k in _FIELDS} if rec else None,
                                          detail=f'restore; read-back {after.status}')
        except AdapterError as err:
            return CompensationResult(True, None, detail=f'compensation outcome unknown: {err.category.value}')
        return CompensationResult(False, None, detail=f'{request.step.action} has no compensation')


# ---- CLI: one-time auth and a live smoke check -----------------------------------------

def _main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description='AccessPilot Google Calendar TEST-account helper')
    p.add_argument('command', choices=('auth', 'check'),
                   help='auth: one-time browser consent, stores token outside repo; '
                        'check: confirm the configured calendar is the marked test calendar (read-only)')
    a = p.parse_args(argv)
    config = GoogleCalendarConfig.from_env()
    creds = load_credentials(config, interactive=(a.command == 'auth'))
    meta = assert_test_calendar(build_service(config, creds), config)
    print(f'OK: test calendar {meta["summary"]!r} (timezone {meta["timeZone"]}); token at {config.token_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
