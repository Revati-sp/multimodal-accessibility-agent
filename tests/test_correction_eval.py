"""Same simulated traces for naive restart and selective replanning.

The calendar is a test double. A correct final state is one live event at the
corrected Friday 5pm schedule, with the portal read still verified. Time is a
fixed cost per action, not a wall clock.
"""

from services.orchestrator.correction_eval import compare_correction_policies


def _row(outcomes, policy, trace):
    return next(item for item in outcomes if item.policy == policy and item.trace == trace)


def test_policies_share_prefixes_and_differ_after_the_correction():
    outcomes = compare_correction_policies()
    names = [item.trace for item in outcomes if item.policy == "selective"]
    assert names == ["verified_write_then_new_date", "verified_read_then_new_date"]
    assert names == [item.trace for item in outcomes if item.policy == "naive_restart"]

    for trace in names:
        selective = _row(outcomes, "selective", trace)
        naive = _row(outcomes, "naive_restart", trace)
        assert selective.prefix_calls == naive.prefix_calls
        assert naive.repeated_actions > selective.repeated_actions
        assert naive.time_ms > selective.time_ms
        assert selective.invalid_external_effects == 0


def test_verified_write_is_not_repeated_by_selective_replan():
    outcomes = compare_correction_policies()
    selective = _row(outcomes, "selective", "verified_write_then_new_date")
    naive = _row(outcomes, "naive_restart", "verified_write_then_new_date")

    assert selective.prefix_calls == ("read-deadline", "create-event")
    assert selective.post_calls == ("create-event-v2", "verify-event-v2")
    assert selective.repeated_actions == 0
    assert selective.time_ms == 145
    assert selective.invalid_external_effects == 0
    assert selective.live_events == (("2026-11-20", "17:00"),)
    assert selective.task_status == "COMPLETED"
    assert selective.correct_final_state is True

    assert naive.post_calls == ("read-deadline", "create-event", "verify-event")
    assert naive.repeated_actions == 2
    assert naive.time_ms == 150
    assert naive.invalid_external_effects == 1
    assert naive.live_events == (("2026-11-19", "16:00"), ("2026-11-20", "17:00"))
    assert naive.correct_final_state is False


def test_restart_can_finish_when_the_write_has_not_happened_yet():
    outcomes = compare_correction_policies()
    selective = _row(outcomes, "selective", "verified_read_then_new_date")
    naive = _row(outcomes, "naive_restart", "verified_read_then_new_date")

    assert selective.prefix_calls == ("read-deadline",)
    assert selective.post_calls == ("create-event-v2", "verify-event-v2")
    assert selective.repeated_actions == 0
    assert selective.time_ms == 120
    assert selective.invalid_external_effects == 0
    assert selective.live_events == (("2026-11-20", "17:00"),)
    assert selective.correct_final_state is True
    assert selective.task_status == "COMPLETED"

    assert naive.repeated_actions == 1
    assert naive.time_ms == 150
    assert naive.invalid_external_effects == 0
    assert naive.post_calls == ("read-deadline", "create-event", "verify-event")
    assert naive.live_events == (("2026-11-20", "17:00"),)
    assert naive.correct_final_state is True
