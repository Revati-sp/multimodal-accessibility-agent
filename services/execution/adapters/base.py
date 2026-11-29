"""Typed action-adapter abstraction for the execution routes (API / DOM / GUI).

An adapter reports what it *did*. ``ExecutionResult.outcome == 'SUCCESS'`` only means the
adapter believes the call succeeded; it is never proof of completion. Completion is
decided by the independent verifier (``services.verifier``) reading external state.

``FAILED`` is also only the adapter's belief: a service can return an error after a
partial save (the S4 partial-side-effect problem). Callers must reconcile every
non-verified write by read-back before any resend or route switch.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from shared.schemas import ExecutionRequest, ExecutionResult, TaskStep

Route = Literal['API', 'DOM', 'GUI']

READ_ACTIONS = frozenset({'read_deadline', 'read_calendar_event', 'verify_calendar_event'})
WRITE_ACTIONS = frozenset({'create_calendar_event', 'update_calendar_event'})


def is_write(step: TaskStep) -> bool:
    return step.action in WRITE_ACTIONS


class ErrorCategory(str, Enum):
    """Why an adapter call did not cleanly succeed. Drives recovery, never retry by itself."""

    UNAVAILABLE = 'UNAVAILABLE'            # service refused (e.g. HTTP 503)
    TIMEOUT = 'TIMEOUT'                    # no reply in time: external effect unknown
    LOCATOR_MISSING = 'LOCATOR_MISSING'    # DOM element not found (e.g. renamed UI)
    OVERLAY_BLOCKING = 'OVERLAY_BLOCKING'  # popup/modal intercepting interaction
    BROWSER_CRASH = 'BROWSER_CRASH'        # browser/page died mid-action
    REJECTED = 'REJECTED'                  # service explicitly rejected input (4xx)
    NOT_AUTHORIZED = 'NOT_AUTHORIZED'      # approval/policy gate refused
    UNSUPPORTED = 'UNSUPPORTED'            # adapter cannot handle this step
    INTERNAL = 'INTERNAL'                  # unexpected adapter bug


# Categories where a write may already have taken effect even though the call "failed".
EFFECT_UNKNOWN_CATEGORIES = frozenset({
    ErrorCategory.TIMEOUT,
    ErrorCategory.BROWSER_CRASH,
    ErrorCategory.INTERNAL,
})


@dataclass(frozen=True)
class ReadBack:
    """Result of reading authoritative external state.

    ``FOUND``: one or more matching records. ``ABSENT``: the source answered and has no
    matching record. ``UNKNOWN``: the source could not answer (down, ambiguous, error).
    """

    status: Literal['FOUND', 'ABSENT', 'UNKNOWN']
    records: tuple[dict[str, Any], ...] = ()
    source: str = ''
    detail: str = ''


@dataclass(frozen=True)
class CompensationResult:
    """Outcome of a scoped, domain-specific undo. Not a rollback guarantee."""

    attempted: bool
    succeeded: bool | None  # None = unknown; must be verified by read-back
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    detail: str = ''


class AdapterError(Exception):
    """Raised by adapters for categorised failures."""

    def __init__(self, category: ErrorCategory, message: str):
        super().__init__(message)
        self.category = category

    @property
    def may_have_side_effect(self) -> bool:
        return self.category in EFFECT_UNKNOWN_CATEGORIES


class ActionAdapter(ABC):
    """Common interface for API, DOM and GUI routes."""

    route: Route
    name: str
    # True only if the target service itself rejects a second write with the same idempotency
    # key (e.g. client-supplied event id -> 409). Enables a bounded same-route resend after a
    # timeout that read-back proved ABSENT. Web forms are never natively idempotent.
    native_idempotency: bool = False

    @abstractmethod
    def can_handle(self, step: TaskStep) -> bool:
        """True if this adapter supports the step's action and application."""

    @abstractmethod
    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """Perform the step once. Must not retry writes internally."""

    @abstractmethod
    def read_back(self, request: ExecutionRequest, external_id: str | None = None) -> ReadBack:
        """Read authoritative state for this logical write (by external id and/or idempotency key)."""

    def compensate(self, request: ExecutionRequest, execution: ExecutionResult) -> CompensationResult:
        """Optional scoped undo for known reversible changes."""
        return CompensationResult(attempted=False, succeeded=None, detail=f'{self.name}: compensation not supported')


def build_result(
    request: ExecutionRequest,
    route: Route,
    outcome: Literal['SUCCESS', 'FAILED', 'UNCERTAIN'],
    *,
    external_id: str | None = None,
    evidence: dict[str, Any] | None = None,
) -> ExecutionResult:
    return ExecutionResult(
        task_id=request.task_id,
        step_id=request.step.id,
        plan_version=request.step.plan_version,
        route=route,
        outcome=outcome,
        idempotency_key=request.idempotency_key,
        external_id=external_id,
        evidence=dict(evidence or {}),
    )


def outcome_for_error(error: AdapterError) -> Literal['FAILED', 'UNCERTAIN']:
    """A failure whose external effect cannot be ruled out is UNCERTAIN, never FAILED."""
    return 'UNCERTAIN' if error.may_have_side_effect else 'FAILED'
