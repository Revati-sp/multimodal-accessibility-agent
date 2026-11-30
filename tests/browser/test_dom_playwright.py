"""Real headless-Chromium tests of the Playwright DOM route against the live MOCK testbed.

Mock only: the browser visits 127.0.0.1, never Google. Ground truth is read from TestbedState.
"""
import httpx
import pytest

pytest.importorskip('playwright.sync_api',
                    reason='optional Playwright extras not installed; see requirements-execution.txt')

from shared.schemas import ExecutionRequest, RiskTier, TaskStep
from services.execution.adapters.dom_playwright import (CalendarUiVocabulary, PlaywrightCalendarDomAdapter,
                                                        PlaywrightMockCalendarReader, PlaywrightPortalDomAdapter)
from services.execution.adapters.mock_calendar_api import MockCalendarApiAdapter
from services.execution.router import ExecutionRouter
from services.execution.write_journal import InMemoryWriteJournal
from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader

ARGS = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00'}


def _req(key='key-00000001', args=ARGS, action='create_calendar_event', application='mock_calendar',
         tier=RiskTier.T1, step_id='create-event'):
    step = TaskStep(id=step_id, plan_version=1, action=action, application=application,
                    arguments=dict(args), risk_tier=tier)
    return ExecutionRequest(task_id='t1', step=step, idempotency_key=key)


def _router(browser, base_url, **dom_kw):
    client = httpx.Client(base_url=base_url)
    verifier = CalendarVerifier(CompositeReader([MockCalendarRestReader(client, timeout=2),
                                                 PlaywrightMockCalendarReader(browser, base_url, timeout_ms=3000)]))
    adapters = [MockCalendarApiAdapter(client, timeout=2),
                PlaywrightCalendarDomAdapter(browser, base_url, timeout_ms=3000, **dom_kw)]
    return ExecutionRouter(adapters, journal=InMemoryWriteJournal(), verifier=verifier)


# ---- adapter alone ----------------------------------------------------------------------

def test_s1_dom_create_fills_form_by_label_and_reports_saved(browser, testbed):
    base_url, state, _ = testbed
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req())
    assert result.outcome == 'SUCCESS' and result.route == 'DOM'
    assert result.evidence['locators'] == {'title': 'Title', 'date': 'Date', 'start_time': 'Start time',
                                           'notes': 'Notes', 'save': 'Save event'}
    [event] = state.events.values()
    assert (event['title'], event['date'], event['start_time'], event['idempotency_key']) == \
           (ARGS['title'], ARGS['date'], ARGS['start_time'], 'key-00000001')
    assert result.external_id == event['id']
    assert ARGS['title'] not in str(result.evidence)  # sanitized evidence


def test_s3_renamed_ui_uses_label_variants(browser, testbed):
    base_url, state, reset = testbed
    reset('S3')
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req())
    assert result.outcome == 'SUCCESS'
    assert result.evidence['locators']['title'] == 'Event name' and result.evidence['locators']['save'] == 'Add to calendar'
    assert len(state.events) == 1


def test_s3_unknown_labels_fail_safely_without_submitting(browser, testbed):
    base_url, state, reset = testbed
    reset('S3')
    strict = CalendarUiVocabulary(title=('Title',), save=('Save event',))  # does not know the renamed UI
    result = PlaywrightCalendarDomAdapter(browser, base_url, vocabulary=strict).execute(_req())
    assert result.outcome == 'FAILED' and result.evidence['error_category'] == 'LOCATOR_MISSING'
    assert result.evidence['submitted'] is False and state.events == {}


def test_s5_overlay_dismissed_then_saved(browser, testbed):
    base_url, state, reset = testbed
    reset('S5')
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req())
    assert result.outcome == 'SUCCESS' and result.evidence['overlay_dismissed'] is True
    assert len(state.events) == 1


def test_s5_overlay_without_safe_dismiss_blocks_before_submit(browser, testbed):
    base_url, state, reset = testbed
    reset('S5')
    no_dismiss = CalendarUiVocabulary(dismiss=('Not a real button',))
    result = PlaywrightCalendarDomAdapter(browser, base_url, vocabulary=no_dismiss).execute(_req())
    assert result.outcome == 'FAILED' and result.evidence['error_category'] == 'OVERLAY_BLOCKING'
    assert state.events == {}


def test_s6_silent_failure_adapter_believes_success(browser, testbed):
    base_url, state, reset = testbed
    reset('S6')
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req())
    assert result.outcome == 'SUCCESS' and state.events == {}  # verifier must catch this (below)


def test_s8_error_page_after_submit_is_uncertain(browser, testbed):
    base_url, state, reset = testbed
    reset('S8')
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req())
    assert result.outcome == 'UNCERTAIN' and result.evidence['submitted'] is True
    assert len(state.events) == 1


def test_real_page_crash_after_submit_is_uncertain(browser, testbed):
    base_url, state, _ = testbed
    adapter = PlaywrightCalendarDomAdapter(browser, base_url, after_submit_hook=lambda page: page.close())
    result = adapter.execute(_req())
    assert result.outcome == 'UNCERTAIN' and result.evidence['error_category'] == 'BROWSER_CRASH'
    assert len(state.events) == 1


def test_validation_error_is_failed_not_uncertain(browser, testbed):
    base_url, state, _ = testbed
    result = PlaywrightCalendarDomAdapter(browser, base_url).execute(_req(args={**ARGS, 'date': '2026-13-45'}))
    assert result.outcome == 'FAILED' and state.events == {}


def test_browser_reader_finds_by_key_and_reports_absence(browser, testbed):
    base_url, state, _ = testbed
    state.create_event(title='Essay', date='2026-12-03', start_time='09:00', notes='ap-key:key-00000009',
                       idempotency_key=None, via='UI')
    reader = PlaywrightMockCalendarReader(browser, base_url)
    found = reader.find(idempotency_key='key-00000009')
    assert found.status == 'FOUND' and found.records[0]['start_time'] == '09:00'
    assert reader.find(idempotency_key='key-missing-01').status == 'ABSENT'


# ---- portal read -------------------------------------------------------------------------

@pytest.mark.parametrize('scenario', ['S1', 'S3', 'S5'])
def test_portal_deadline_read_by_column_header(browser, testbed, scenario):
    base_url, state, reset = testbed
    reset(scenario)
    target = state.assignments[0]
    result = PlaywrightPortalDomAdapter(browser, base_url).execute(
        _req(key='read-key-0001', args={'assignment_id': target.id}, action='read_deadline',
             application='student_portal', tier=RiskTier.T0, step_id='read-deadline'))
    assert result.outcome == 'SUCCESS'
    assert (result.evidence['assignment']['due_date'], result.evidence['assignment']['due_time']) == \
           (target.due_date, target.due_time)


# ---- full router with real browser fallback ----------------------------------------------

def test_router_s2_api_down_real_browser_fallback(browser, testbed):
    base_url, state, reset = testbed
    reset('S2')
    out = _router(browser, base_url).execute(_req())
    assert out.decision == 'VERIFIED' and [a.route for a in out.attempts] == ['API', 'DOM']
    assert len(state.events) == 1 and state.write_log[0]['via'] == 'UI'


def test_router_s4_partial_save_found_by_browser_read_no_duplicate(browser, testbed):
    base_url, state, reset = testbed
    reset('S4')
    out = _router(browser, base_url).execute(_req())
    assert out.decision == 'VERIFIED' and [a.route for a in out.attempts] == ['API']
    assert out.verification.evidence['source'] == 'mock_calendar_ui_browser'
    assert len(state.events) == 1


def test_router_s6_silent_failure_never_done(browser, testbed):
    base_url, state, reset = testbed
    reset('S6')
    out = _router(browser, base_url).execute(_req())
    assert out.decision == 'ROUTES_EXHAUSTED' and state.events == {}


def test_router_s8_crash_reconciled_exactly_one_event(browser, testbed):
    base_url, state, reset = testbed
    reset('S8')
    out = _router(browser, base_url).execute(_req())
    assert out.decision == 'VERIFIED' and out.attempts[-1].outcome == 'UNCERTAIN'
    assert len(state.events) == 1
