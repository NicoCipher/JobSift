from datetime import UTC, datetime, timedelta

import pytest

from validation.discovery_budget_v1.recovery import ExpiredBoard, plan_recovery_split
from validation.discovery_budget_v1.replay import ActiveBoard, FutureOpportunity, UncheckedBoard

NOW = datetime(2026, 12, 14, 17, 30, 47, 893347, tzinfo=UTC)
MIN_DEADLINE = datetime(2026, 12, 15, 0, 35, 4, 999890, tzinfo=UTC)
NEXT_NOMINAL = datetime(2026, 12, 15, 0, 43, tzinfo=UTC)
HOUR = timedelta(hours=1)
OBSERVED_GAP = timedelta(hours=10, minutes=43, seconds=48, microseconds=583245)
FIXTURE_SLACK = timedelta(minutes=5)


def active(prefix, count, *, last_age):
    return tuple(
        ActiveBoard(f"fresh:{prefix}-{i:04d}", NOW - HOUR * last_age)
        for i in range(count)
    )


def expired(count):
    return tuple(
        ExpiredBoard(f"expired:{i:04d}", NOW - timedelta(hours=50, minutes=i))
        for i in range(count)
    )


def pending(count):
    return tuple(
        UncheckedBoard(f"unchecked:{i:04d}", NOW - timedelta(hours=2))
        for i in range(count)
    )


def split(**kwargs):
    defaults = {
        "now": NOW,
        "active": (),
        "expired": (),
        "unchecked": pending(80),
        "future_slots": (FutureOpportunity(NOW + OBSERVED_GAP, 300),),
        "completion_slack": FIXTURE_SLACK,
        "current_already_spent": 0,
        "snapshot_quality": "complete",
        "recovery_quality": "complete",
        "timeline_proven": True,
        "enabled": True,
    }
    return plan_recovery_split(**(defaults | kwargs))


def test_complete_fresh_protection_can_allow_fifteen_probes_ahead_of_known_expired_recovery():
    urgent = active("deadline", 270, last_age=41)
    later = active("later-release", 50, last_age=21)
    old = expired(390)
    result = split(active=later + urgent, expired=old)

    assert result.plan.status == "feasible"
    assert result.plan.unprotected == ()
    assert result.plan.renew_now == tuple(row.identity for row in urgent)
    assert result.plan.future_renewals == (
        (NOW + OBSERVED_GAP, tuple(row.identity for row in later)),
    )
    assert result.plan.probe_now == tuple(row.identity for row in pending(15))
    assert result.recover_now == tuple(row.identity for row in old[-15:][::-1])
    assert result.recovery_waiting == 375
    assert result.total_logical_checks_now == 300


def test_zero_probe_room_when_fresh_deadlines_need_all_current_slots():
    urgent = active("deadline", 300, last_age=41)
    result = split(active=urgent, expired=expired(400))

    assert result.plan.status == "feasible"
    assert len(result.plan.renew_now) == 300
    assert result.plan.unprotected == result.plan.probe_now == result.recover_now == ()
    assert result.total_logical_checks_now == 300


def test_unknown_future_cannot_reuse_the_spent_pilot_slot():
    active_lower_bound = tuple(
        ActiveBoard(f"fresh:{i:03d}", MIN_DEADLINE - 48 * HOUR)
        for i in range(299)
    )
    # The known historical pass is already spent. Even granting this optimistic
    # nominal next slot as a hypothetical, its timestamp misses the lower bound.
    modeled = split(
        active=active_lower_bound,
        expired=expired(80),
        current_already_spent=300,
        future_slots=(FutureOpportunity(NEXT_NOMINAL, 300),),
    )
    assert modeled.plan.status == "infeasible"
    assert len(modeled.plan.unprotected) == 299
    assert modeled.plan.renew_now == modeled.plan.probe_now == modeled.recover_now == ()
    assert modeled.total_logical_checks_now == 300

    no_proof = split(
        active=active_lower_bound, expired=expired(80), current_already_spent=300,
        future_slots=(FutureOpportunity(NEXT_NOMINAL, 300),), timeline_proven=False,
    )
    assert no_proof.plan.status == "unproven"
    assert no_proof.plan.probe_now == no_proof.recover_now == ()


def test_missed_attested_window_blocks_probe_and_recovery_if_any_protected_loss():
    first = active("deadline", 270, last_age=41)
    later = active("later-release", 50, last_age=21)
    result = split(active=first + later, expired=expired(90), future_slots=(FutureOpportunity(NOW + 28 * HOUR, 300),))
    assert result.plan.status == "infeasible"
    assert result.plan.unprotected == tuple(board.identity for board in later)
    assert result.plan.probe_now == result.recover_now == ()
    assert result.total_logical_checks_now == 270


@pytest.mark.parametrize(
    "kwargs",
    [
        {"recovery_quality": "unknown"},
        {"recovery_quality": "fallback"},
        {"snapshot_quality": "unknown"},
        {"expired": None},
        {"current_already_spent": None},
        {"expired": (ExpiredBoard("expired:actually-fresh", NOW - 47 * HOUR),)},
        {"expired": (ExpiredBoard("expired:exact-boundary", NOW - 48 * HOUR),)},
        {"active": (ActiveBoard("fresh:actually-expired", NOW - 49 * HOUR),)},
        {"expired": (ExpiredBoard("FRESH:alias-0000", NOW - 50 * HOUR),),
         "active": active("alias", 1, last_age=40)},
    ],
)
def test_ambiguous_recovery_or_protection_does_not_authorize_a_probe(kwargs):
    result = split(**kwargs)
    assert result.plan.status == "unproven"
    assert result.plan.probe_now == result.recover_now == ()
    if kwargs.get("current_already_spent", 0) is None:
        assert result.total_logical_checks_now is None


def test_recovery_is_disabled_unless_explicitly_opted_in():
    result = split(enabled=False, expired=expired(150))
    assert result.plan.status == "disabled"
    assert result.plan.probe_now == result.recover_now == ()


def test_future_unused_budget_limits_probes_and_can_make_renewals_infeasible():
    existing = active("deadline", 300, last_age=41)
    old = expired(80)
    start = NOW + 4 * HOUR
    feasible = split(
        active=existing, expired=old,
        future_slots=(FutureOpportunity(start, 9),),
    )
    assert feasible.plan.status == "feasible"
    assert len(feasible.plan.renew_now) == 291
    assert len(feasible.plan.future_renewals[0][1]) == 9
    assert len(feasible.plan.probe_now) == 9
    assert feasible.plan.unprotected == feasible.recover_now == ()
    assert feasible.total_logical_checks_now == 300

    infeasible = split(
        active=existing, expired=old, current_already_spent=10,
        future_slots=(FutureOpportunity(start, 9),),
    )
    assert infeasible.plan.status == "infeasible"
    assert len(infeasible.plan.unprotected) == 1
    assert infeasible.plan.probe_now == infeasible.recover_now == ()


@pytest.mark.parametrize(
    ("lead_time", "expected", "protected_misses", "probes"),
    [
        (timedelta(microseconds=1), "infeasible", 5, 0),
        (FIXTURE_SLACK, "infeasible", 5, 0),
        (FIXTURE_SLACK + timedelta(microseconds=1), "feasible", 0, 15),
    ],
)
def test_near_deadline_reserves_the_whole_completion_window(
    lead_time, expected, protected_misses, probes,
):
    protected = active("deadline", 25, last_age=41)
    deadline = protected[0].expires_at
    result = split(
        active=protected, expired=expired(80), current_already_spent=280,
        future_slots=(FutureOpportunity(deadline - lead_time, 25),),
    )
    assert result.plan.status == expected
    assert len(result.plan.unprotected) == protected_misses
    assert len(result.plan.probe_now) == probes
    assert result.recover_now == ()
    assert result.total_logical_checks_now == 300
