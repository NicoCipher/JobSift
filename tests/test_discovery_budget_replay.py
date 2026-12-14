from datetime import UTC, datetime, timedelta

import pytest

from job_scout.source_discovery import candidate_from_url
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.discovery_budget_v1.replay import (
    ActiveBoard,
    FutureOpportunity,
    UncheckedBoard,
    plan_discovery_budget,
)

NOW = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def active(prefix, count, *, age):
    return tuple(ActiveBoard(f"active:{prefix}-{n:04d}", NOW - age * HOUR) for n in range(count))


def unchecked(count):
    return tuple(UncheckedBoard(f"new:{n:04d}", NOW - HOUR) for n in range(count))


def shadow(*, existing=(), pending=(), windows=(8,), **kwargs):
    args = {
        "now": NOW,
        "active": tuple(existing),
        "unchecked": tuple(pending),
        "future_slots": tuple(
            FutureOpportunity(NOW + h * HOUR, kwargs.get("capacity", 300))
            for h in windows
        ),
        "completion_slack": timedelta(minutes=5),
        "current_already_spent": 0,
        "snapshot_quality": "complete",
        "timeline_proven": True,
        "enabled": True,
    }
    return plan_discovery_budget(**(args | kwargs))


def test_fully_urgent_replay_has_no_safe_first_probe_at_real_logical_cap():
    existing = active("urgent", 300, age=43)
    result = shadow(existing=existing, pending=unchecked(3560))

    assert result.status == "feasible"
    assert result.urgent_existing == result.logical_checks_now == 300
    assert result.renew_now == tuple(board.identity for board in existing)
    assert result.probe_now == result.unprotected == ()
    assert result.future_renewals == ((NOW + 8 * HOUR, ()),)


def test_staggered_healthy_evidence_leaves_first_probes_without_increasing_checks():
    urgent = active("urgent", 150, age=43)
    staggered = active("staggered", 150, age=30)
    result = shadow(existing=staggered[::-1] + urgent, pending=unchecked(3560)[::-1])

    assert result.status == "feasible"
    assert result.urgent_existing == 150
    assert result.renew_now == tuple(board.identity for board in urgent)
    assert result.probe_now == tuple(board.identity for board in unchecked(150))
    assert result.future_renewals == ((NOW + 8 * HOUR, tuple(b.identity for b in staggered)),)
    assert result.logical_checks_now == 300
    assert result.unprotected == ()


def test_insufficient_total_capacity_is_explicit_not_a_silent_split():
    board = active("unexpected", 1, age=42)[0]
    existing = active("urgent", 300, age=43) + (board,)
    result = shadow(existing=existing, pending=unchecked(3560))

    assert result.status == "infeasible"
    assert result.logical_checks_now == 300
    assert result.unprotected == (board.identity,)
    assert result.probe_now == ()


def test_losing_the_next_opportunity_cannot_lend_its_capacity():
    today = active("urgent", 2, age=43)
    future = active("later", 2, age=32)
    have_slot = shadow(
        existing=today + future, pending=unchecked(3), windows=(8,), capacity=3
    )
    missed_slot = shadow(
        existing=today + future, pending=unchecked(3), windows=(16,), capacity=3
    )
    assert have_slot.status == "feasible" and len(have_slot.probe_now) == 1
    # Exactly at hour 16 is too late; excess known renewals are named.
    assert missed_slot.status == "infeasible"
    assert missed_slot.probe_now == ()
    assert len(missed_slot.unprotected) == 1


def test_existing_urgent_guard_holds_even_if_short_next_slot_precedes_expiry():
    existing = active("urgent", 2, age=43)
    result = shadow(existing=existing, pending=unchecked(2), windows=(2,), capacity=2)
    assert result.renew_now == tuple(board.identity for board in existing)
    assert result.probe_now == ()


def test_first_probes_do_not_steal_capacity_from_later_release_times():
    today = active("due", 2, age=35)
    future = active("younger", 3, age=21)
    result = shadow(existing=today + future, pending=unchecked(4), windows=(8,), capacity=3)

    assert result.status == "feasible"
    assert result.renew_now == tuple(board.identity for board in today)
    assert len(result.probe_now) == 1
    assert result.future_renewals == ((NOW + 8 * HOUR, tuple(b.identity for b in future)),)


@pytest.mark.parametrize(
    "unproven",
    [
        {"snapshot_quality": "fallback"},
        {"snapshot_quality": "unknown"},
        {"timeline_proven": False},
        {"timeline_proven": "false"},
        {"timeline_proven": 1},
        {"future_slots": None},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, 20),) * 2},
        {"future_slots": (FutureOpportunity(NOW + 48 * HOUR, 20),)},
        {"future_slots": (FutureOpportunity(NOW + timedelta(minutes=4), 20),)},
        {"future_slots": (NOW + 8 * HOUR,)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, None),)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, 0),)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, -1),)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, 301),)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, True),)},
        {"future_slots": (FutureOpportunity(NOW + 8 * HOUR, "20"),)},
        {"future_slots": [FutureOpportunity(NOW + 8 * HOUR, 20)]},
        {"completion_slack": None},
        {"completion_slack": timedelta(0)},
        {"completion_slack": timedelta(microseconds=-1)},
        {"completion_slack": "300"},
        {"current_already_spent": None},
    ],
)
def test_unverified_inputs_never_approve_first_probes(unproven):
    result = shadow(pending=unchecked(10), **unproven)
    assert result.status == "unproven"
    assert result.urgent_existing is None
    assert result.logical_checks_now == 0
    assert result.probe_now == ()


@pytest.mark.parametrize("not_enabled", ["false", "true", 1, False])
def test_only_an_explicit_boolean_opt_in_enables_shadow(not_enabled):
    result = shadow(pending=unchecked(5), enabled=not_enabled)
    assert result.status == "disabled"
    assert result.logical_checks_now == 0


def test_shadow_is_off_by_default_and_cannot_request_extra_capacity():
    result = plan_discovery_budget(now=NOW, active=(), unchecked=unchecked(2), future_slots=())
    assert result.status == "disabled" and result.logical_checks_now == 0
    with pytest.raises(ValueError, match="300 logical checks"):
        shadow(capacity=301)


def test_repeated_identity_and_unknown_last_health_fail_closed():
    one = active("due", 1, age=32)[0]
    duplicate = UncheckedBoard(one.identity, NOW - HOUR)
    assert shadow(existing=(one,), pending=(duplicate,)).status == "unproven"
    naive = ActiveBoard(one.identity, one.checked_at.replace(tzinfo=None))
    assert shadow(existing=(naive,)).status == "unproven"


@pytest.mark.parametrize(("hours_old", "baseline_probes", "shadow_probes"), [(43, 0, 0), (41, 2, 0), (30, 2, 2)])
def test_existing_store_and_shadow_use_same_units_without_writing_from_shadow(
    tmp_path, hours_old, baseline_probes, shadow_probes
):
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "shadow-fixture.sqlite3"))
    existing = []
    pending = []
    for i in range(8):
        url = f"https://boards.greenhouse.io/fixture{i}/jobs/12345678"
        candidate = candidate_from_url(url)
        assert candidate is not None
        key = candidate["target_identity"]
        store.observe_candidate(
            **candidate,
            discovery_source="synthetic-fixture",
            crawl_id="fixture",
            query_id="fixture",
            captured_at="20261212000000",
            discovered_url=url,
            observed_at=NOW - 47 * HOUR,
        )
        if i < 4:
            when = NOW - hours_old * HOUR
            store.record_health(
                target_identity=key,
                checked_at=when,
                result={
                    "classification": "active",
                    "current_postings": 3,
                    "http_status": 200,
                    "inventory_exact": True,
                    "request_count": 3,  # Requests differ from logical checks.
                },
            )
            existing.append(ActiveBoard(key, when))
        else:
            pending.append(UncheckedBoard(key, NOW - 47 * HOUR))

    current = store.health_candidates(now=NOW, limit=4)
    plan = shadow(existing=existing, pending=pending, capacity=4, windows=(8,))
    assert plan.status == "feasible"
    assert plan.logical_checks_now == len(current) == 4
    assert len(plan.probe_now) == shadow_probes
    assert sum(r["health_selection_reason"] == "new_candidate" for r in current) == baseline_probes
    assert store.health_candidates(now=NOW, limit=4) == current
