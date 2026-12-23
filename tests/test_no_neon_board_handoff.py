import json
from datetime import UTC, datetime, timedelta

import pytest

from validation.no_neon_discovery.board_handoff import MAX_BYTES, export_history, restore_history
from validation.no_neon_discovery.board_history import BoardHistory, VerifiedJobEvidence

NOW = datetime(2026, 12, 19, 16, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)
CAPS = {"ashby": 2}


def sample(path):
    origin = BoardHistory(path)
    for identity in ("ashby:productive", "ashby:slow", "ashby:new"):
        origin.stage_board("ashby", identity, first_due=NOW)
    origin.record_check(
        "ashby:productive", "run1", observed=NOW, next_due=NOW, requests=1,
        status="success", verified=(VerifiedJobEvidence("job-1", NOW),),
    )
    origin.record_check(
        "ashby:slow", "run1", observed=NOW, next_due=LATER, requests=1, status="rate_limited",
    )
    return origin


def test_clean_runner_uses_exact_previous_plan_and_keeps_cooldown(tmp_path):
    origin = sample(tmp_path / "origin.sqlite")
    snapshot = export_history(origin, as_of=NOW)
    assert snapshot == export_history(origin, as_of=NOW)
    restored = restore_history(snapshot, tmp_path / "clean.sqlite", now=NOW)
    for moment in (NOW, LATER):
        assert restored.plan(moment, provider_caps=CAPS, global_cap=2) == origin.plan(
            moment, provider_caps=CAPS, global_cap=2,
        )
    assert [x.identity for x in restored.plan(NOW, provider_caps=CAPS, global_cap=2)["ashby"]] == [
        "ashby:productive", "ashby:new",
    ]


def test_stale_oversized_or_invalid_handoff_is_not_an_empty_history(tmp_path):
    origin = sample(tmp_path / "origin.sqlite")
    snapshot = export_history(origin, as_of=NOW)
    target = tmp_path / "new.sqlite"
    with pytest.raises(ValueError, match="expired"):
        restore_history(snapshot, target, now=NOW + timedelta(hours=49))
    with pytest.raises(ValueError, match="size"):
        restore_history(b"x" * (MAX_BYTES + 1), target, now=NOW)
    tampered = json.loads(snapshot)
    tampered["events"][-1][2][0] = int(LATER.timestamp())
    with pytest.raises(ValueError, match="future"):
        restore_history(json.dumps(tampered).encode(), target, now=NOW)
    assert not target.exists()


def test_restore_never_overwrites_existing_history(tmp_path):
    origin = sample(tmp_path / "origin.sqlite")
    destination = tmp_path / "existing.sqlite"
    destination.write_bytes(b"existing file")
    with pytest.raises(FileExistsError):
        restore_history(export_history(origin, as_of=NOW), destination, now=NOW)
    assert destination.read_bytes() == b"existing file"
