from datetime import UTC, datetime, timedelta

import pytest

from validation.no_neon_discovery.board_history import BoardHistory, VerifiedJobEvidence

START = datetime(2026, 12, 19, 10, tzinfo=UTC)
NEXT = START + timedelta(hours=2)
AS = {"ashby": 2}


def test_reopen_two_run_history_reuses_verified_yield_not_reposted_or_unverified(tmp_path):
    db = tmp_path / "evidence.sqlite3"
    history = BoardHistory(db)
    for key in ("ashby:busy", "ashby:productive", "ashby:new"):
        history.stage_board("ashby", key, first_due=START)
    proof = VerifiedJobEvidence("ashby-post-a", START)
    for run in ("one", "two"):
        history.record_check(
            "ashby:productive", run, observed=START, next_due=NEXT,
            requests=2, status="success", verified=(proof,),
        )
    history.record_check(
        "ashby:busy", "one", observed=START, next_due=NEXT,
        requests=7, status="success",
    )
    result = BoardHistory(db).plan(NEXT, provider_caps=AS, global_cap=2)["ashby"]
    assert [(x.identity, x.verified_recent_unique, x.recent_requests) for x in result] == [
        ("ashby:productive", 1, 4), ("ashby:new", 0, 0),
    ]


def test_cooldown_survives_replay_and_conflicting_replace_is_rejected(tmp_path):
    history = BoardHistory(tmp_path / "evidence.sqlite3")
    board = "ashby:throttled"
    history.stage_board("ashby", board, first_due=START)
    row = {"observed": START, "next_due": NEXT, "requests": 1, "status": "rate_limited"}
    history.record_check(board, "one", **row)
    history.record_check(board, "one", **row)
    with pytest.raises(ValueError, match="conflicting"):
        history.record_check(board, "one", **(row | {"next_due": START}))
    assert not history.plan(START, provider_caps=AS, global_cap=2)["ashby"]
    assert history.plan(NEXT, provider_caps=AS, global_cap=2)["ashby"][0].is_unseen


def test_only_fresh_verified_evidence_and_approved_providers_are_supported(tmp_path):
    history = BoardHistory(tmp_path / "evidence.sqlite3")
    with pytest.raises(ValueError, match="outside"):
        history.stage_board("workday", "workday:held", first_due=START)
    history.stage_board("ashby", "ashby:example", first_due=START)
    fields = {"observed": START, "next_due": NEXT, "requests": 1, "status": "success"}
    with pytest.raises(ValueError, match="verified"):
        history.record_check("ashby:example", "run", **fields, verified=({"is_review": True},))
    old = VerifiedJobEvidence("original", START - timedelta(hours=73))
    with pytest.raises(ValueError, match="outside"):
        history.record_check("ashby:example", "run", **fields, verified=(old,))
    assert history.plan(START, provider_caps=AS, global_cap=2)["ashby"][0].is_unseen
