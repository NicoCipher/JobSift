from datetime import UTC, datetime, timedelta

import pytest

from scripts.replay_board_swaps import replay


def report(i):
    now = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(hours=i)
    stamp = now.isoformat()
    rows = [
        {
            "source": "greenhouse",
            "target_identity": f"greenhouse:{j}",
            "status": "invalid_target",
            "started_at": stamp,
            "completed_at": stamp,
            "previous_completed_at": (now - timedelta(hours=1)).isoformat(),
            "raw_postings_received": 0,
            "normalized_jobs": 0,
        }
        for j in range(62)
    ]
    return {
        "coverage": {"observed": {"run_id": str(i), "targets": rows}},
        "fan_in": {
            "run_id": str(i),
            "collection_started_at": stamp,
            "collection_completed_at": stamp,
            "persisted_at": stamp,
            "status": "partial",
            "replayed": False,
            "metrics": {"targets_attempted": len(rows)},
        },
    }


def inputs():
    return {"verified": [f"greenhouse:new{i}" for i in range(10)], "known": [], "protected": []}


def test_bounded_and_recovery_is_visible_without_lookahead():
    history = [report(i) for i in range(3)]
    later = report(3)
    result = replay(history, later, inputs())
    assert result["repeat_failures"] == 62
    assert result["held_out_invalid_empty"] == 6
    assert (
        result["retained_count"] + len(result["listing_checks"]) + result["follow_up_limit"] == 62
    )
    for row in later["coverage"]["observed"]["targets"]:
        row["status"] = "success"
    second = replay(history, later, inputs())
    assert second["recheck_at"] == result["recheck_at"]
    assert second["held_out_other"] == 6
    assert not replay(history, report(26), inputs())["recheck_at"]


def test_protect_productive_partial_throttled_and_unobserved():
    history = [report(i) for i in range(3)]
    rows = history[1]["coverage"]["observed"]["targets"]
    rows[9]["status"] = "partial"
    rows[8]["status"] = "rate_limited"
    rows[7]["raw_postings_received"] = 1
    rows[6]["previous_completed_at"] = None
    rows[5]["normalized_jobs"] = 1
    data = inputs()
    data["protected"] = ["greenhouse:4"]
    result = replay(history, report(3), data)
    assert result["repeat_failures"] == 56
    assert not set(result["recheck_at"]) & {f"greenhouse:{i}" for i in range(4, 10)}


def test_no_double_spending_and_no_substitution_without_roots():
    history = [report(i) for i in range(3)]
    data = {
        "known": ["greenhouse:known"],
        "protected": [],
        "verified": [
            "greenhouse:KNOWN",
            "greenhouse:2",
            "greenhouse:x",
            "greenhouse:X",
            "ashby:foreign",
        ],
    }
    result = replay(history, report(3), data)
    assert result["listing_checks"] == ["greenhouse:x"]
    assert len(result["recheck_at"]) == 3
    data["verified"] = []
    assert not replay(history, report(3), data)["recheck_at"]


@pytest.mark.parametrize("case", ["repeat", "future", "replayed", "duplicate", "missing"])
def test_bad_receipts(case):
    history = [report(i) for i in range(3)]
    if case == "repeat":
        history[1] = history[0]
    if case == "future":
        history[2] = report(4)
    if case == "replayed":
        history[2]["fan_in"]["replayed"] = True
    if case == "duplicate":
        rows = history[0]["coverage"]["observed"]["targets"]
        rows[1] = rows[0]
    if case == "missing":
        history.pop()
    with pytest.raises(ValueError):
        replay(history, report(3), inputs())


def test_returning_board_uses_one_slot_and_unique_prior_delivery_ids():
    data = inputs()
    data["known"] = ["greenhouse:past", "greenhouse:dup", "greenhouse:8"]
    data["prior_links"] = [
        f"https://job-boards.greenhouse.io/{board}/jobs/{job}"
        for board, ids in [
            ("past", ["1", "2"]),
            ("dup", ["1", "1?utm_source=alias", "1/"]),
            ("unknown", ["1", "2", "3"]),
            ("8", ["1", "2", "3", "4"]),
        ]
        for job in ids
    ]
    history = [report(i) for i in range(3)]
    result = replay(history, report(3), data)
    assert result["listing_checks"] == [
        "greenhouse:past",
        "greenhouse:new0",
        "greenhouse:new1",
        "greenhouse:new2",
    ]
    assert "greenhouse:8" not in result["recheck_at"]
    assert result["retained_count"] + 4 + result["follow_up_limit"] == 62
    data["verified"] = []
    data["details"] = 1
    result = replay(history, report(3), data)
    assert result["listing_checks"] == ["greenhouse:past"]
    assert result["retained_count"] == 60
    assert not replay(history, report(26), data)["listing_checks"]
