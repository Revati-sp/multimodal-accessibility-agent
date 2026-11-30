"""Playwright DOM-route adapters for the offline mock testbed (real headless browser).

Requires the optional extras in requirements-execution.txt. Targets ONLY the mock portal and
mock calendar pages in testbed/app.py; it is not a Google Calendar UI adapter.

Locator policy: accessible role / label / text selectors only. Each field has an ordered list of
known label variants (configurable); if none matches exactly once the adapter reports
LOCATOR_MISSING instead of guessing. Overlays are dismissed only through a "Dismiss"/"Close"-type
button; the adapter never clicks "Accept"/"Agree" on consent dialogs.

Side-effect rule: any failure BEFORE the submit click means nothing was sent -> FAILED. Any
failure from the submit click onward (crash, timeout, error page) -> UNCERTAIN, so the router
must reconcile by read-back before any resend or route switch.

Evidence is sanitized: URL path, the status message, which locator variants matched. No page
text, titles or screenshots are stored.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

from playwright.sync_api import Browser, Locator, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

from .base import ActionAdapter, AdapterError, ErrorCategory, ReadBack, build_result
from .mock_calendar_api import key_note

KEY_MARKER = re.compile(r'ap-key:([A-Za-z0-9_.:-]{8,128})')
SAVED_MESSAGE = re.compile(r'Saved event\s+(\S+)')


@dataclass(frozen=True)
class CalendarUiVocabulary:
    """Known label variants, most preferred first. Extend when a UI legitimately changes."""

    title: Sequence[str] = ('Title', 'Event name')
    date: Sequence[str] = ('Date', 'Day')
    start_time: Sequence[str] = ('Start time', 'Starts at')
    notes: Sequence[str] = ('Notes', 'Details')
    save: Sequence[str] = ('Save event', 'Add to calendar')
    form_name: str = 'New event'
    dismiss: Sequence[str] = ('Dismiss', 'Close', 'No thanks')


@dataclass(frozen=True)
class PortalUiVocabulary:
    course: Sequence[str] = ('Course', 'Class')
    title: Sequence[str] = ('Assignment', 'Task')
    due_date: Sequence[str] = ('Due date', 'Deadline')
    due_time: Sequence[str] = ('Due time', 'Time')
    dismiss: Sequence[str] = ('Dismiss', 'Close', 'No thanks')


class _BrowserPage:
    """Fresh isolated context per action (no cookies/state shared between actions)."""

    def __init__(self, browser: Browser, base_url: str, timeout_ms: int):
        self.browser, self.base_url, self.timeout_ms = browser, base_url, timeout_ms

    def __enter__(self) -> Page:
        self.context = self.browser.new_context(base_url=self.base_url)
        self.context.set_default_timeout(self.timeout_ms)
        self.context.set_default_navigation_timeout(self.timeout_ms)
        return self.context.new_page()

    def __exit__(self, *exc: Any) -> None:
        try:
            self.context.close()
        except PlaywrightError:
            pass  # context may already be gone after a simulated crash


def _one(candidates: Sequence[tuple[str, Locator]], what: str) -> tuple[str, Locator]:
    for label, loc in candidates:
        if loc.count() == 1:
            return label, loc
    raise AdapterError(ErrorCategory.LOCATOR_MISSING, f'{what}: none of {[c[0] for c in candidates]} found exactly once')


def dismiss_overlay(page: Page, names: Sequence[str]) -> bool:
    """Close a blocking modal via a dismiss-type button. Returns True if one was dismissed."""
    dialog = page.get_by_role('dialog')
    if dialog.count() == 0 or not dialog.first.is_visible():
        return False
    for name in names:
        button = dialog.first.get_by_role('button', name=name, exact=True)
        if button.count() == 1:
            button.click()
            if dialog.count() == 0 or not dialog.first.is_visible():
                return True
    raise AdapterError(ErrorCategory.OVERLAY_BLOCKING, 'modal dialog could not be dismissed safely')


class PlaywrightCalendarDomAdapter(ActionAdapter):
    route = 'DOM'
    name = 'playwright_mock_calendar_dom'

    def __init__(self, browser: Browser, base_url: str, *, timeout_ms: int = 5000,
                 vocabulary: CalendarUiVocabulary = CalendarUiVocabulary(),
                 after_submit_hook: Callable[[Page], None] | None = None):
        """``after_submit_hook`` is TEST-ONLY fault injection (e.g. close the page to simulate a crash)."""
        self.browser, self.base_url, self.timeout_ms = browser, base_url, timeout_ms
        self.vocab, self.after_submit_hook = vocabulary, after_submit_hook

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'mock_calendar' and step.action == 'create_calendar_event'

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        evidence: dict[str, Any] = {'adapter': self.name, 'locators': {}}
        submitted = False
        try:
            with _BrowserPage(self.browser, self.base_url, self.timeout_ms) as page:
                try:
                    page.goto('/calendar')
                    evidence['overlay_dismissed'] = dismiss_overlay(page, self.vocab.dismiss)
                    form = page.get_by_role('form', name=self.vocab.form_name)
                    scope = form if form.count() == 1 else page
                    args = request.step.arguments
                    values = {'title': args.get('title', ''), 'date': args.get('date', ''),
                              'start_time': args.get('start_time') or '',
                              'notes': key_note(request.idempotency_key, str(args.get('notes', '')))}
                    for fld, value in values.items():
                        if not value:
                            continue
                        label, loc = _one([(l, scope.get_by_label(l, exact=True))
                                           for l in getattr(self.vocab, fld)], fld)
                        loc.fill(str(value))
                        evidence['locators'][fld] = label
                        if loc.input_value() != str(value):
                            # e.g. browser refused an impossible date: never submit a form that differs
                            raise AdapterError(ErrorCategory.REJECTED, f'{fld} field did not accept the value')
                    save_label, save = _one([(n, scope.get_by_role('button', name=n, exact=True))
                                             for n in self.vocab.save], 'save button')
                    evidence['locators']['save'] = save_label

                    submitted = True  # from here on, the write may reach the server
                    with page.expect_response(lambda r: r.request.method == 'POST'
                                              and urlparse(r.url).path == '/calendar/ui/events') as info:
                        save.click()
                    response = info.value
                    evidence['submit_http_status'] = response.status
                    if self.after_submit_hook is not None:
                        self.after_submit_hook(page)
                    if response.status >= 500:
                        raise AdapterError(ErrorCategory.BROWSER_CRASH,
                                           f'no confirmation page after submit (http {response.status})')
                    page.wait_for_load_state()
                    evidence['url_path'] = urlparse(page.url).path
                    alert = page.get_by_role('alert')
                    if alert.count():
                        raise AdapterError(ErrorCategory.REJECTED, 'form showed a validation error')
                    status = page.get_by_role('status')
                    match = SAVED_MESSAGE.search(status.first.inner_text()) if status.count() else None
                    if not match:
                        raise AdapterError(ErrorCategory.INTERNAL, 'no save confirmation shown')
                    evidence['status_text'] = match.group(0)
                    return build_result(request, self.route, 'SUCCESS', external_id=match.group(1), evidence=evidence)
                except PlaywrightTimeout as exc:
                    raise AdapterError(ErrorCategory.TIMEOUT if submitted else ErrorCategory.LOCATOR_MISSING,
                                       type(exc).__name__) from exc
                except PlaywrightError as exc:
                    raise AdapterError(ErrorCategory.BROWSER_CRASH if submitted else ErrorCategory.UNAVAILABLE,
                                       type(exc).__name__) from exc
        except PlaywrightError as exc:  # browser/context could not even start: nothing sent
            err = AdapterError(ErrorCategory.UNAVAILABLE, type(exc).__name__)
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'error_category': err.category.value,
                                          'detail': str(err), 'submitted': False})
        except AdapterError as err:
            if not submitted:
                outcome = 'FAILED'      # nothing was sent
            elif err.category == ErrorCategory.REJECTED:
                outcome = 'FAILED'      # server answered with a validation error; nothing saved
            else:
                outcome = 'UNCERTAIN'   # sent, but outcome not confirmed: must reconcile
            return build_result(request, self.route, outcome,
                                evidence={**evidence, 'error_category': err.category.value,
                                          'detail': str(err), 'submitted': submitted})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        reader = PlaywrightMockCalendarReader(self.browser, self.base_url, timeout_ms=self.timeout_ms)
        return reader.find(idempotency_key=request.idempotency_key, external_id=external_id)


class PlaywrightMockCalendarReader:
    """Reads the mock calendar's event list in a real browser (testbed markup only)."""

    source = 'mock_calendar_ui_browser'

    def __init__(self, browser: Browser, base_url: str, *, timeout_ms: int = 5000,
                 authoritative_for_absence: bool = True):
        self.browser, self.base_url, self.timeout_ms = browser, base_url, timeout_ms
        self.authoritative_for_absence = authoritative_for_absence

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        if not idempotency_key and not external_id:
            return ReadBack('UNKNOWN', (), self.source, 'no lookup key')
        try:
            with _BrowserPage(self.browser, self.base_url, self.timeout_ms) as page:
                response = page.goto('/calendar')
                if response is None or response.status != 200:
                    return ReadBack('UNKNOWN', (), self.source, f'http {response.status if response else "none"}')
                records = []
                for item in page.locator('li[data-event-id]').all():
                    notes = item.locator('.ev-notes').inner_text()
                    key = KEY_MARKER.search(notes)
                    records.append({'id': item.get_attribute('data-event-id'),
                                    'title': item.locator('.ev-title').inner_text(),
                                    'date': item.locator('time').get_attribute('datetime'),
                                    'start_time': item.locator('.ev-time').inner_text().strip() or None,
                                    'idempotency_key': key.group(1) if key else None})
        except PlaywrightError as exc:
            return ReadBack('UNKNOWN', (), self.source, type(exc).__name__)
        hits = [r for r in records if (r['idempotency_key'] == idempotency_key if idempotency_key
                                       else r['id'] == external_id)]
        return ReadBack('FOUND' if hits else 'ABSENT', tuple(hits), self.source)


class PlaywrightPortalDomAdapter(ActionAdapter):
    """Reads an assignment deadline from the mock portal table (T0 read)."""

    route = 'DOM'
    name = 'playwright_mock_portal_dom'

    def __init__(self, browser: Browser, base_url: str, *, timeout_ms: int = 5000,
                 vocabulary: PortalUiVocabulary = PortalUiVocabulary()):
        self.browser, self.base_url, self.timeout_ms, self.vocab = browser, base_url, timeout_ms, vocabulary

    def can_handle(self, step: TaskStep) -> bool:
        return step.application == 'student_portal' and step.action == 'read_deadline'

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        evidence: dict[str, Any] = {'adapter': self.name}
        try:
            with _BrowserPage(self.browser, self.base_url, self.timeout_ms) as page:
                page.goto('/portal')
                table = page.get_by_role('table')
                if table.count() != 1:
                    raise AdapterError(ErrorCategory.LOCATOR_MISSING, 'assignment table not found')
                headers = [h.inner_text().strip() for h in table.get_by_role('columnheader').all()]
                cols = {}
                for fld in ('course', 'title', 'due_date', 'due_time'):
                    match = next((headers.index(v) for v in getattr(self.vocab, fld) if v in headers), None)
                    if match is None:
                        raise AdapterError(ErrorCategory.LOCATOR_MISSING, f'column for {fld} not found')
                    cols[fld] = match
                rows = []
                for row in table.locator('tbody').get_by_role('row').all():
                    cells = row.get_by_role('cell').all()
                    due_cell = cells[cols['due_date']]
                    rows.append({'id': row.get_attribute('data-assignment-id'),
                                 'course': cells[cols['course']].inner_text().strip(),
                                 'title': cells[cols['title']].inner_text().strip(),
                                 'due_date': due_cell.locator('time').get_attribute('datetime')
                                 or due_cell.inner_text().strip(),
                                 'due_time': cells[cols['due_time']].inner_text().strip()})
        except AdapterError as err:
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'error_category': err.category.value, 'detail': str(err)})
        except PlaywrightError as exc:
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'error_category': ErrorCategory.UNAVAILABLE.value,
                                          'detail': type(exc).__name__})
        args = request.step.arguments
        if args.get('assignment_id'):
            rows = [r for r in rows if r['id'] == args['assignment_id']]
        for fld in ('course', 'title'):
            if args.get(fld):
                rows = [r for r in rows if r[fld].lower() == str(args[fld]).lower()]
        if len(rows) != 1:
            return build_result(request, self.route, 'FAILED',
                                evidence={**evidence, 'reason': 'ambiguous' if rows else 'not_found',
                                          'candidates': len(rows)})
        return build_result(request, self.route, 'SUCCESS', external_id=rows[0]['id'],
                            evidence={**evidence, 'assignment': rows[0]})

    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        return ReadBack('UNKNOWN', (), self.name, 'read-only adapter: nothing to read back')
