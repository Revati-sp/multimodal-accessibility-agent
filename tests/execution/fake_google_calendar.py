"""In-memory stand-in for the googleapiclient Calendar v3 Resource (events + calendars).

Mimics the behaviours the adapter relies on, as documented for the real API:
client-supplied event ids (409 on reuse, including ids of deleted events), deleted events kept
as status=cancelled, privateExtendedProperty filtering, showDeleted, and rendering times in the
requested timeZone. Fault flags inject timeouts/outages. NOT a substitute for the live opt-in test.
"""
from __future__ import annotations

import copy
from datetime import datetime
from zoneinfo import ZoneInfo

import httplib2
from googleapiclient.errors import HttpError


def _http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({'status': status}), b'{"error": {"message": "fake"}}')


class _Req:
    def __init__(self, fake, fn):
        self.fake, self.fn = fake, fn

    def execute(self, num_retries=0):
        assert num_retries == 0, 'adapter must not let the client library retry'
        return self.fn()


class FakeGoogleCalendar:
    def __init__(self, calendars=None, tz='America/Los_Angeles'):
        self.calendars_meta = calendars or {'test-cal@group.calendar.google.com': 'AccessPilot Test calendar',
                                            'personal@group.calendar.google.com': 'Family'}
        self.tz = tz
        self.store: dict[str, dict[str, dict]] = {c: {} for c in self.calendars_meta}
        self.calls: list[tuple[str, str]] = []
        # fault injection (each consumed once unless noted)
        self.insert_timeout_after_save = False
        self.insert_timeout_before_save = False
        self.insert_status: int | None = None   # e.g. 403, 500
        self.reads_unavailable = False           # persistent while True

    # ---- resources ---------------------------------------------------------------
    def calendars(self):
        fake = self

        class Calendars:
            def get(self, calendarId):
                def run():
                    if calendarId not in fake.calendars_meta:
                        raise _http_error(404)
                    return {'id': calendarId, 'summary': fake.calendars_meta[calendarId], 'timeZone': fake.tz}
                return _Req(fake, run)
        return Calendars()

    def events(self):
        return _Events(self)

    # ---- helpers -----------------------------------------------------------------
    def live_events(self, cal):
        return [e for e in self.store[cal].values() if e['status'] != 'cancelled']

    def render(self, event, tz):
        e = copy.deepcopy(event)
        for edge in ('start', 'end'):
            part = e.get(edge, {})
            if 'dateTime' in part:
                dt = datetime.fromisoformat(part['dateTime'])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=ZoneInfo(part.get('timeZone') or self.tz))
                part['dateTime'] = dt.astimezone(ZoneInfo(tz or self.tz)).isoformat()
        return e


class _Events:
    def __init__(self, fake: FakeGoogleCalendar):
        self.fake = fake

    def _cal(self, calendarId):
        if calendarId not in self.fake.store:
            raise _http_error(404)
        return self.fake.store[calendarId]

    def insert(self, calendarId, body):
        f = self.fake

        def run():
            f.calls.append(('insert', calendarId))
            cal = self._cal(calendarId)
            if f.insert_status:
                status, f.insert_status = f.insert_status, None
                raise _http_error(status)
            if f.insert_timeout_before_save:
                f.insert_timeout_before_save = False
                raise TimeoutError('read timed out')
            eid = body.get('id')
            if eid in cal:
                raise _http_error(409)
            event = {**copy.deepcopy(body), 'id': eid, 'status': 'confirmed'}
            cal[eid] = event
            if f.insert_timeout_after_save:
                f.insert_timeout_after_save = False
                raise TimeoutError('read timed out')
            return f.render(event, None)
        return _Req(f, run)

    def get(self, calendarId, eventId, timeZone=None):
        f = self.fake

        def run():
            f.calls.append(('get', calendarId))
            if f.reads_unavailable:
                raise _http_error(503)
            event = self._cal(calendarId).get(eventId)
            if event is None:
                raise _http_error(404)
            return f.render(event, timeZone)
        return _Req(f, run)

    def list(self, calendarId, privateExtendedProperty=None, showDeleted=False, timeZone=None, maxResults=250):
        f = self.fake

        def run():
            f.calls.append(('list', calendarId))
            if f.reads_unavailable:
                raise _http_error(503)
            items = list(self._cal(calendarId).values())
            if not showDeleted:
                items = [e for e in items if e['status'] != 'cancelled']
            if privateExtendedProperty:
                k, v = privateExtendedProperty.split('=', 1)
                items = [e for e in items if e.get('extendedProperties', {}).get('private', {}).get(k) == v]
            return {'items': [f.render(e, timeZone) for e in items[:maxResults]]}
        return _Req(f, run)

    def patch(self, calendarId, eventId, body):
        f = self.fake

        def run():
            f.calls.append(('patch', calendarId))
            event = self._cal(calendarId).get(eventId)
            if event is None or event['status'] == 'cancelled':
                raise _http_error(404)
            event.update(copy.deepcopy(body))
            return f.render(event, None)
        return _Req(f, run)

    def delete(self, calendarId, eventId):
        f = self.fake

        def run():
            f.calls.append(('delete', calendarId))
            event = self._cal(calendarId).get(eventId)
            if event is None:
                raise _http_error(404)
            if event['status'] == 'cancelled':
                raise _http_error(410)
            event['status'] = 'cancelled'  # id stays reserved, like the real API
            return {}
        return _Req(f, run)
