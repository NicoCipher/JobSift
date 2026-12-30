from datetime import UTC, datetime, timedelta

import pytest

from validation.no_neon_discovery.board_plan import BoardEvidence, plan_boards

NOW = datetime(2026, 12, 19, 16, tzinfo=UTC)


def board(key, hits=0, requests=0, unseen=False, delay=0):
    return BoardEvidence(
        key, key.split(":")[0], NOW + timedelta(hours=delay), unseen, hits, requests,
    )


def test_productive_boards_rank_by_verified_unique_yield_and_reserve_exploration():
    rows = [
        board("greenhouse:large", 5, 50), board("ashby:productive", 4, 5),
        board("lever:next", unseen=True), board("ashby:other", unseen=True),
        board("personio:reviews-only", 0, 3),
    ]
    assert [b.identity for b in plan_boards(rows, NOW, capacity=3)] == [
        "ashby:productive", "greenhouse:large", "ashby:other",
    ]


def test_plan_respects_cooldown_and_excludes_manual_only_providers():
    rows = [
        board("workday:control", 8, 1), board("gem:control", 8, 1),
        board("ashby:later", 8, 1, delay=1), board("workable:due", 1, 3),
    ]
    assert [b.identity for b in plan_boards(rows, NOW, capacity=3)] == ["workable:due"]


def test_duplicates_cannot_inflate_priority():
    with pytest.raises(ValueError, match="duplicate"):
        plan_boards([board("lever:one", 2, 3), board("lever:ONE", 2, 3)], NOW, capacity=2)


def test_provider_budget_preserves_exploration_and_never_steals_other_slots():
    from validation.no_neon_discovery.board_plan import plan_by_provider

    rows = [
        board("greenhouse:top", 12, 2), board("greenhouse:next", 10, 2),
        board("greenhouse:new", unseen=True), board("ashby:steady", 2, 4),
        board("ashby:new", unseen=True), board("workday:stay-manual", 99, 1),
    ]
    plan = plan_by_provider(rows, NOW, provider_caps={"greenhouse": 2, "ashby": 2}, global_cap=4)
    assert [r.identity for r in plan["greenhouse"]] == ["greenhouse:top", "greenhouse:new"]
    assert [r.identity for r in plan["ashby"]] == ["ashby:steady", "ashby:new"]
    with pytest.raises(ValueError, match="provider budgets"):
        plan_by_provider(rows, NOW, provider_caps={"greenhouse": 3, "ashby": 2}, global_cap=4)


def test_request_budget_reserves_discovery_and_accounts_for_expensive_boards():
    from validation.no_neon_discovery.board_plan import plan_with_request_budget

    rows = [
        board("greenhouse:proven", 3, 2), board("greenhouse:new", unseen=True),
        board("workable:proven", 3, 8), board("workable:new", unseen=True),
    ]
    cfg = {
        "provider_caps": {"greenhouse": 2, "workable": 2},
        "request_cost": {"greenhouse": 1, "workable": 4},
        "discovery_requests": 2,
    }
    plan = plan_with_request_budget(rows, NOW, total_requests=8, **cfg)
    assert {x.identity for x in plan.boards} == {
        "greenhouse:proven", "greenhouse:new", "workable:proven",
    }
    assert (plan.board_requests, plan.discovery_requests, plan.available_requests) == (6, 2, 0)
    assert not plan_with_request_budget(rows, NOW, total_requests=2, **cfg).boards
    with pytest.raises(ValueError, match="request budget"):
        plan_with_request_budget(rows, NOW, total_requests=1, **cfg)
