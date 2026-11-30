"""Independent verification of calendar writes by reading authoritative external state.

Contract (docs/api-contracts.md): ``verifier.verify(ExecutionResult, expected_state) -> VerificationResult``.

The verifier never trusts the adapter's response body. It looks the event up through a
``CalendarReader`` (a separate read path onto the authoritative calendar) by idempotency key
and, when available, external id, then compares title, date, time and ids.

Status mapping (VerificationResult.status is frozen to VERIFIED / ABSENT / UNKNOWN):
  VERIFIED - exactly one record for this logical write, all expected fields match.
  ABSENT   - the authoritative source answered and holds no record for this write.
  UNKNOWN  - source unavailable/errored, duplicate records, id mismatch, or field mismatch.
             A record that exists with wrong fields is UNKNOWN (not ABSENT) so it can never
             trigger a blind resend; ``evidence.reason`` says why.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from shared.schemas import ExecutionRequest, ExecutionResult, VerificationResult

from services.execution.adapters.base import ReadBack

COMPARED_FIELDS = ('title', 'date', 'start_time')


@dataclass(frozen=True)
class ExpectedEvent:
    """Expected authoritative state after a write.

    Create: looked up by idempotency key (finds duplicates too). Update: looked up by
    ``external_id`` of the event being changed; only the changed fields are compared.
    """

    title: str | None = None
    date: str | None = None        # ISO date YYYY-MM-DD
    start_time: str | None = None  # HH:MM, optional
    idempotency_key: str = ''
    external_id: str | None = None  # set for updates of an existing event

    @classmethod
    def from_request(cls, request: ExecutionRequest) -> 'ExpectedEvent':
        args = request.step.arguments
        opt = lambda k: str(args[k]) if args.get(k) else None  # noqa: E731
        if request.step.action == 'update_calendar_event':
            if not args.get('event_id'):
                raise ValueError(f'step {request.step.id!r}: update needs event_id; cannot verify')
            expected = cls(title=opt('title'), date=opt('date'), start_time=opt('start_time'),
                           idempotency_key=request.idempotency_key, external_id=str(args['event_id']))
            if not any(getattr(expected, f) for f in COMPARED_FIELDS):
                raise ValueError(f'step {request.step.id!r}: update changes no verifiable field')
            return expected
        missing = [k for k in ('title', 'date') if not args.get(k)]
        if missing:
            raise ValueError(f'step {request.step.id!r} lacks expected fields {missing}; cannot verify')
        return cls(title=opt('title'), date=opt('date'), start_time=opt('start_time'),
                   idempotency_key=request.idempotency_key)

    def as_dict(self) -> dict[str, Any]:
        return {'title': self.title, 'date': self.date, 'start_time': self.start_time}


class CalendarReader(Protocol):
    """Read-only access to the authoritative calendar, independent of the write path."""

    source: str

    def find(self, *, idempotency_key: str | None = None, external_id: str | None = None) -> ReadBack:
        """Look up by idempotency key if given (returns all matches), else by external id."""
        ...


class CalendarVerifier:
    def __init__(self, reader: CalendarReader):
        self.reader = reader

    def verify(self, execution: ExecutionResult, expected: ExpectedEvent) -> VerificationResult:
        key = execution.idempotency_key
        if expected.idempotency_key and expected.idempotency_key != key:
            return self._result(execution, 'UNKNOWN', reason='expected_key_mismatch')
        is_update = expected.external_id is not None
        target_id = expected.external_id or execution.external_id
        try:
            read = self.reader.find(idempotency_key=None if is_update else key, external_id=target_id)
        except Exception as exc:  # reader failure must never look like success or absence
            return self._result(execution, 'UNKNOWN', reason='reader_error', detail=type(exc).__name__)

        base = {'source': read.source or getattr(self.reader, 'source', 'unknown'),
                'idempotency_key': key, 'adapter_route': execution.route,
                'adapter_outcome': execution.outcome}
        if read.status == 'UNKNOWN':
            return self._result(execution, 'UNKNOWN', reason='source_unavailable', detail=read.detail, **base)
        if read.status == 'ABSENT' or not read.records:
            return self._result(execution, 'ABSENT', reason='no_record_for_write', **base)
        if len(read.records) > 1:
            return self._result(execution, 'UNKNOWN', reason='duplicate_records',
                                record_count=len(read.records),
                                external_ids=[r.get('id') for r in read.records], **base)

        record = read.records[0]
        if not is_update and record.get('idempotency_key') not in (None, key):
            return self._result(execution, 'UNKNOWN', reason='idempotency_key_mismatch', **base)
        if target_id and record.get('id') != target_id:
            # Adapter reported an id that the authoritative store does not hold for this write.
            return self._result(execution, 'UNKNOWN', reason='external_id_mismatch',
                                reported_external_id=target_id,
                                stored_external_id=record.get('id'), **base)

        mismatches = {f: {'expected': getattr(expected, f), 'actual': record.get(f)}
                      for f in COMPARED_FIELDS
                      if getattr(expected, f) is not None and record.get(f) != getattr(expected, f)}
        if mismatches:
            return self._result(execution, 'UNKNOWN', reason='field_mismatch', mismatches=mismatches,
                                external_id=record.get('id'), **base)
        return self._result(execution, 'VERIFIED', reason='record_matches', external_id=record.get('id'),
                            compared_fields=[f for f in COMPARED_FIELDS if getattr(expected, f) is not None],
                            record=_sanitize(record), **base)

    @staticmethod
    def _result(execution: ExecutionResult, status: str, **evidence: Any) -> VerificationResult:
        return VerificationResult(task_id=execution.task_id, step_id=execution.step_id,
                                  status=status, evidence=evidence)


_EVIDENCE_FIELDS = ('id', 'title', 'date', 'start_time', 'idempotency_key')


def _sanitize(record: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields needed as evidence; drop descriptions/attendees/etc."""
    return {k: record.get(k) for k in _EVIDENCE_FIELDS if k in record}
