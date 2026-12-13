"""Builds a ready-to-use ``ExecutionService`` from its parts. MOCK TESTBED or Google TEST calendar only.

The orchestrator and the gateway call one of these instead of assembling routers,
adapters and verifiers themselves:

    service = build_mock_service('http://127.0.0.1:8800', journal=..., approvals=..., sink=...)
    service = build_service_from_env(sink=platform.event_sink)

Parts are injected, never invented:
  journal   -> ``WriteIntentJournal``  (orchestrator: ``services.orchestrator.write_journal.PostgresWriteJournal``)
  approvals -> ``ApprovalChecker``     (orchestrator: ``services.orchestrator.approvals.PostgresApprovalLedger``)
  sink      -> ``EventSink``           (gateway: ``services.gateway.events.RedisStreamSink``)

Environment (``build_service_from_env``):
  ACCESSPILOT_TESTBED_URL          base URL of the mock portal + calendar testbed (required)
  DATABASE_URL                     PostgreSQL for the durable journal and approval ledger
  ACCESSPILOT_ALLOW_IN_MEMORY=1    dev only: allow in-memory journal/ledger when DATABASE_URL is unset
  ACCESSPILOT_ALLOW_T1_WRITES      '1' (default) auto-allows reversible T1 test writes; '0' needs a grant
  ACCESSPILOT_LIVE_GOOGLE=1        also route 'google_calendar' steps to the Google TEST calendar
                                   (see docs/google-calendar-setup.md; needs a token from the auth step).
                                   Google writes ALWAYS need a bound approval, whatever ALLOW_T1_WRITES says.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

from services.verifier.calendar_verifier import CalendarVerifier
from services.verifier.readers import CompositeReader, MockCalendarRestReader, MockCalendarUiReader

from .adapters.gui_mock import MockGuiCalendarAdapter
from .adapters.mock_calendar_api import MockCalendarApiAdapter
from .adapters.mock_portal_api import MockPortalApiAdapter
from .approvals import ApprovalChecker, ExecutionPolicy, InMemoryApprovalLedger
from .events import EventSink
from .locks import KeyLock, PostgresAdvisoryKeyLock
from .router import ExecutionRouter
from .service import ExecutionService
from .write_journal import InMemoryWriteJournal, WriteIntentJournal


def build_mock_service(base_url: str | None = None, *, journal: WriteIntentJournal,
                       approvals: ApprovalChecker | None = None, sink: EventSink | None = None,
                       policy: ExecutionPolicy = ExecutionPolicy(), client: httpx.Client | None = None,
                       browser: Any | None = None, include_mock_gui: bool = True,
                       timeout_s: float = 5.0, key_lock: KeyLock | None = None) -> ExecutionService:
    """Service for the mock testbed: ``student_portal`` reads and ``mock_calendar`` writes.

    Routes API -> DOM -> GUI (GUI is the MOCK adapter). DOM is the real Playwright adapter when a
    Playwright ``browser`` is given, else the simulated form post. Verification reads the
    calendar REST API and its web page independently of the write path.
    ``client`` (e.g. a FastAPI TestClient) replaces the HTTP client built from ``base_url``.
    """
    if client is None:
        if not base_url:
            raise ValueError('base_url or client is required')
        client = httpx.Client(base_url=base_url.rstrip('/'), timeout=timeout_s)
    if browser is not None:
        from .adapters.dom_playwright import PlaywrightCalendarDomAdapter, PlaywrightMockCalendarReader
        if not base_url:
            raise ValueError('base_url is required for the browser route')
        dom = PlaywrightCalendarDomAdapter(browser, base_url, timeout_ms=int(timeout_s * 1000))
        ui_reader = PlaywrightMockCalendarReader(browser, base_url, timeout_ms=int(timeout_s * 1000))
    else:
        from testbed.form_post_adapter import FormPostCalendarAdapter
        dom = FormPostCalendarAdapter(client, timeout=timeout_s)
        ui_reader = MockCalendarUiReader(client, timeout=timeout_s)
    routes = [MockCalendarApiAdapter(client, timeout=timeout_s), dom]
    if include_mock_gui:
        routes.append(MockGuiCalendarAdapter(client, timeout=timeout_s))
    verifier = CalendarVerifier(CompositeReader([MockCalendarRestReader(client, timeout=timeout_s), ui_reader]))
    router = ExecutionRouter([MockPortalApiAdapter(client, timeout=timeout_s), *routes], journal=journal,
                             verifier=verifier, approvals=approvals, policy=policy)
    return ExecutionService({'student_portal': router, 'mock_calendar': router}, sink, key_lock=key_lock)


def google_router(google_service: Any, config: Any, *, journal: WriteIntentJournal,
                  approvals: ApprovalChecker | None = None,
                  policy: ExecutionPolicy = ExecutionPolicy()) -> ExecutionRouter:
    """Router for the dedicated Google TEST calendar (API route only, Google read-back)."""
    from .adapters.google_calendar import GoogleCalendarApiAdapter, GoogleCalendarReader
    return ExecutionRouter([GoogleCalendarApiAdapter(google_service, config)], journal=journal,
                           verifier=CalendarVerifier(GoogleCalendarReader(google_service, config)),
                           approvals=approvals, policy=policy)


def build_service_from_env(*, sink: EventSink | None = None, env: dict[str, str] | None = None) -> ExecutionService:
    env = dict(os.environ if env is None else env)
    base_url = env.get('ACCESSPILOT_TESTBED_URL', '').strip()
    if not base_url:
        raise ValueError('ACCESSPILOT_TESTBED_URL is required (mock testbed base URL)')
    dsn = env.get('DATABASE_URL', '').strip()
    if dsn:
        from services.orchestrator.approvals import PostgresApprovalLedger
        from services.orchestrator.write_journal import PostgresWriteJournal
        journal: WriteIntentJournal = PostgresWriteJournal(dsn)
        approvals: ApprovalChecker = PostgresApprovalLedger(dsn)
        key_lock: KeyLock | None = PostgresAdvisoryKeyLock(dsn)  # several gateway/worker processes
    elif env.get('ACCESSPILOT_ALLOW_IN_MEMORY') == '1':
        journal, approvals = InMemoryWriteJournal(), InMemoryApprovalLedger()  # dev only: lost on restart
        key_lock = None  # in-memory journal means a single process anyway
    else:
        raise ValueError('DATABASE_URL is required for the durable journal '
                         '(set ACCESSPILOT_ALLOW_IN_MEMORY=1 for in-memory dev mode)')
    flag = env.get('ACCESSPILOT_ALLOW_T1_WRITES', '1').strip()
    if flag not in ('0', '1'):
        raise ValueError("ACCESSPILOT_ALLOW_T1_WRITES must be '0' or '1'")
    policy = ExecutionPolicy(allow_t1_writes=flag == '1')
    service = build_mock_service(base_url, journal=journal, approvals=approvals, sink=sink, policy=policy,
                                 key_lock=key_lock)
    if env.get('ACCESSPILOT_LIVE_GOOGLE') == '1':
        from .adapters import google_calendar as gc
        config = gc.GoogleCalendarConfig.from_env()
        gservice = gc.build_service(config, gc.load_credentials(config, interactive=False))
        gc.assert_test_calendar(gservice, config)
        # A real external calendar: never auto-allow writes, even reversible T1 ones.
        service.routers['google_calendar'] = google_router(gservice, config, journal=journal,
                                                           approvals=approvals,
                                                           policy=ExecutionPolicy(allow_t1_writes=False))
    return service
