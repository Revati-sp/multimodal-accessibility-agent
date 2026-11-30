"""Read paths onto the authoritative calendar, independent of the write path.

``MockCalendarRestReader`` and ``MockCalendarUiReader`` target the offline testbed only
(``testbed/app.py``). The UI reader parses the mock calendar's HTML listing over plain HTTP;
it is NOT a browser/Playwright reader and NOT a Google Calendar reader.

``CompositeReader`` combines read paths so reconciliation still works when one is down
(e.g. API outage in S4): any FOUND wins; ABSENT only counts from a reader configured as
authoritative for absence; otherwise UNKNOWN.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any, Sequence

import httpx

from services.execution.adapters.base import ReadBack

KEY_MARKER = re.compile(r'ap-key:([A-Za-z0-9_.:-]{8,128})')


class MockCalendarRestReader:
    source = 'mock_calendar_rest'

    def __init__(self, client: httpx.Client, *, timeout: float = 5.0, authoritative_for_absence: bool = True):
        self.client, self.timeout = client, timeout
        self.authoritative_for_absence = authoritative_for_absence

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        try:
            if idempotency_key:
                r = self.client.get('/calendar/api/events', params={'idempotency_key': idempotency_key},
                                    timeout=self.timeout)
                if r.status_code == 200:
                    events = tuple(r.json().get('events', []))
                    return ReadBack('FOUND' if events else 'ABSENT', events, self.source)
            elif external_id:
                r = self.client.get(f'/calendar/api/events/{external_id}', timeout=self.timeout)
                if r.status_code == 200:
                    return ReadBack('FOUND', (r.json(),), self.source)
                if r.status_code == 404:
                    return ReadBack('ABSENT', (), self.source)
            else:
                return ReadBack('UNKNOWN', (), self.source, 'no lookup key')
            return ReadBack('UNKNOWN', (), self.source, f'http {r.status_code}')
        except httpx.HTTPError as exc:
            return ReadBack('UNKNOWN', (), self.source, type(exc).__name__)


class _CalendarListParser(HTMLParser):
    """Extracts <li data-event-id> entries from the mock calendar page."""

    _FIELDS = {'ev-title': 'title', 'ev-time': 'start_time', 'ev-notes': 'notes'}

    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None
        self._field: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'li' and 'data-event-id' in a:
            self._current = {'id': a['data-event-id'], 'title': '', 'date': None, 'start_time': '', 'notes': ''}
        elif self._current is not None:
            if tag == 'time' and a.get('datetime'):
                self._current['date'] = a['datetime']
            elif tag == 'span' and a.get('class') in self._FIELDS:
                self._field = self._FIELDS[a['class']]

    def handle_data(self, data):
        if self._current is not None and self._field:
            self._current[self._field] += data

    def handle_endtag(self, tag):
        if tag == 'span':
            self._field = None
        elif tag == 'li' and self._current is not None:
            rec = self._current
            rec['start_time'] = rec['start_time'].strip() or None
            match = KEY_MARKER.search(rec['notes'])
            rec['idempotency_key'] = match.group(1) if match else None
            self.records.append(rec)
            self._current = None


class MockCalendarUiReader:
    """Reads the mock calendar's rendered event list over HTTP (no browser)."""

    source = 'mock_calendar_ui_html'

    def __init__(self, client: httpx.Client, *, timeout: float = 5.0, authoritative_for_absence: bool = True):
        self.client, self.timeout = client, timeout
        self.authoritative_for_absence = authoritative_for_absence

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        if not idempotency_key and not external_id:
            return ReadBack('UNKNOWN', (), self.source, 'no lookup key')
        try:
            r = self.client.get('/calendar', timeout=self.timeout)
        except httpx.HTTPError as exc:
            return ReadBack('UNKNOWN', (), self.source, type(exc).__name__)
        if r.status_code != 200:
            return ReadBack('UNKNOWN', (), self.source, f'http {r.status_code}')
        parser = _CalendarListParser()
        parser.feed(r.text)
        if idempotency_key:
            hits = [x for x in parser.records if x['idempotency_key'] == idempotency_key]
        else:
            hits = [x for x in parser.records if x['id'] == external_id]
        return ReadBack('FOUND' if hits else 'ABSENT', tuple(hits), self.source)


class CompositeReader:
    def __init__(self, readers: Sequence[Any]):
        self.readers = list(readers)
        self.source = '+'.join(r.source for r in self.readers)

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        reads = []
        for reader in self.readers:
            try:
                reads.append((reader, reader.find(idempotency_key=idempotency_key, external_id=external_id)))
            except Exception as exc:  # one broken reader must not hide the others
                reads.append((reader, ReadBack('UNKNOWN', (), reader.source, type(exc).__name__)))
        found = [rb for _, rb in reads if rb.status == 'FOUND']
        if found:
            merged: dict[str, dict[str, Any]] = {}
            for rb in found:
                for rec in rb.records:
                    merged.setdefault(rec.get('id'), rec)
            return ReadBack('FOUND', tuple(merged.values()), '+'.join(rb.source for rb in found))
        absent = [rb for reader, rb in reads
                  if rb.status == 'ABSENT' and getattr(reader, 'authoritative_for_absence', False)]
        if absent:
            return ReadBack('ABSENT', (), '+'.join(rb.source for rb in absent))
        return ReadBack('UNKNOWN', (), self.source, '; '.join(f'{rb.source}: {rb.detail}' for _, rb in reads))
