from datetime import datetime, timedelta, timezone

from shared.schemas import ExecutionRequest, RiskTier, TaskStep
from services.execution.approvals import (ApprovalGrant, ExecutionPolicy, InMemoryApprovalLedger,
                                          arguments_digest, authorize, effective_tier)

NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
ARGS = {'title': 'CS 601 essay', 'date': '2026-12-03'}


def _req(tier=RiskTier.T2, action='create_calendar_event', version=1, key='key-00000001', args=ARGS, approved=False):
    step = TaskStep(id='create-event', plan_version=version, action=action, application='mock_calendar',
                    arguments=dict(args), risk_tier=tier)
    return ExecutionRequest(task_id='t1', step=step, idempotency_key=key, approved=approved)


def _grant(version=1, args=ARGS, expires=NOW + timedelta(minutes=5), approval_id='a1'):
    return ApprovalGrant(approval_id=approval_id, user_id='u1', task_id='t1', step_id='create-event',
                         plan_version=version, action='create_calendar_event',
                         arguments_digest=arguments_digest(args), expires_at=expires)


def test_t0_read_allowed():
    req = _req(tier=RiskTier.T0, action='read_deadline')
    assert authorize(req, None, now=NOW).allowed


def test_planner_cannot_down_tier_a_write():
    req = _req(tier=RiskTier.T0)  # write declared T0 by planner
    assert effective_tier(req) == RiskTier.T1
    assert not authorize(req, None, ExecutionPolicy(allow_t1_writes=False), now=NOW).allowed


def test_t1_allowed_by_policy_only():
    req = _req(tier=RiskTier.T1)
    assert authorize(req, None, ExecutionPolicy(allow_t1_writes=True), now=NOW).allowed
    assert not authorize(req, None, ExecutionPolicy(allow_t1_writes=False), now=NOW).allowed


def test_t2_blocked_without_grant_even_if_client_says_approved():
    decision = authorize(_req(approved=True), InMemoryApprovalLedger(), now=NOW)
    assert not decision.allowed and 'insufficient' in decision.reason


def test_t2_allowed_with_bound_grant():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant())
    decision = authorize(_req(), ledger, now=NOW)
    assert decision.allowed and decision.approval_id == 'a1'


def test_t2_stale_plan_version_rejected():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant(version=1))
    assert not authorize(_req(version=2), ledger, now=NOW).allowed


def test_t2_changed_arguments_rejected():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant())
    assert not authorize(_req(args={**ARGS, 'date': '2026-12-04'}), ledger, now=NOW).allowed


def test_t2_expired_grant_rejected():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant(expires=NOW - timedelta(seconds=1)))
    assert not authorize(_req(), ledger, now=NOW).allowed


def test_t2_approval_cannot_be_replayed_for_another_write():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant())
    assert authorize(_req(key='key-00000001'), ledger, now=NOW).allowed
    assert authorize(_req(key='key-00000001'), ledger, now=NOW).allowed  # same logical write retry
    replay = authorize(_req(key='key-99999999'), ledger, now=NOW)
    assert not replay.allowed and 'replay' in replay.reason


def test_t3_never_auto_executes_even_with_grant():
    ledger = InMemoryApprovalLedger(); ledger.add(_grant())
    assert not authorize(_req(tier=RiskTier.T3, approved=True), ledger, now=NOW).allowed
