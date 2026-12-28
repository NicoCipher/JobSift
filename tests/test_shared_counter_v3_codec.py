"""Version 3 data shape only; no issuer, live migration, or source authority."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_shared_index_counter_snapshot import NOW, CounterCheckpointTests

from job_scout.storage.shared_index_counter_snapshot import (
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import _encode, _validate_state
from job_scout.storage.shared_quota_v2_preview import (
    CursorImage,
    TrustedPredecessorFixture,
    preview_v1_to_v2,
    snapshot_digest,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE


def _hold(source, seconds):
    return CursorImage(
        "free-index:" + source,
        "__cooldown__",
        _encode(
            {
                "until": (NOW + timedelta(seconds=seconds)).isoformat(),
                "reason": "http_429",
                "seconds": seconds,
            }
        ),
        0,
        1,
        NOW.isoformat(),
    )


def _v2(rows):
    witness = TrustedPredecessorFixture(snapshot_digest(rows), True, True, True, True)
    plan = preview_v1_to_v2(rows, witness)
    assert not plan.admission_authority
    return plan.rows


def test_legacy_frame_bytes_remain_exact_and_old_writer_holds_v2():
    legacy = CounterCheckpointTests().rows()
    for rows, version in ((legacy, 1), ((*legacy, _hold("pegel", 60)), 2)):
        ordered = sorted(rows, key=lambda row: (row.discovery_source, row.query_id))
        payload = [
            [r.query_id, json.loads(r.crawl_id), r.page, r.pages, r.updated_at]
            for r in ordered
            if r.discovery_source == SHARED_INDEX_QUOTA_SOURCE
        ]
        expected = {"version": version, "rows": payload}
        if version == 2:
            pegel = next(r for r in rows if r.discovery_source == "free-index:pegel")
            expected["pegel_cooldown"] = [json.loads(pegel.crawl_id), pegel.updated_at]
        assert encode_counter_checkpoint(rows) == _encode(expected).encode()
    rows = _v2(legacy)
    state = json.loads(next(r.crawl_id for r in rows if r.query_id == "__state__"))
    with pytest.raises(ValueError):
        _validate_state(state)


def _new_rows():
    rows = _v2(CounterCheckpointTests().rows())
    run = NOW.date().isoformat() + ":" + str(uuid4())
    token = str(uuid4())
    added = CursorImage(
        SHARED_INDEX_QUOTA_SOURCE,
        "run:" + run,
        _encode(
            {"record_cap": 1, "request_cap": 1, "attempts": [[token, "yubhub", 1, None, False]]}
        ),
        1,
        41,
        NOW.isoformat(),
    )
    output = []
    for row in rows:
        if row.query_id == "__state__":
            state = json.loads(row.crawl_id)
            state.update(yub_pending=1, yub_requests=1, pending_attempts=2, day_pending_attempts=2)
            row = replace(row, crawl_id=_encode(state))
        output.append(row)
    return (*output, added, _hold("pegel", 60), _hold("yubhub", 600))


def test_new_frame_preserves_separate_pending_yub_and_both_holds():
    rows = _new_rows()
    raw = encode_counter_checkpoint(rows)
    frame = json.loads(raw)
    assert frame["version"] == 3
    assert [entry[0] for entry in frame["cooldowns"]] == ["pegel", "yubhub"]
    assert set(decode_counter_checkpoint(raw)) == set(rows)
    assert encode_counter_checkpoint(tuple(reversed(rows))) == raw


@pytest.mark.parametrize(
    "case",
    [
        "missing_yub_run",
        "duplicate_hold",
        "wrong_cooldown",
        "unknown_source",
        "old_frame_new_state",
        "new_frame_old_state",
        "wrong_order",
        "missing_current_request",
        "extra_jeh",
    ],
)
def test_bad_frame_or_ambiguous_counters_hold(case):
    rows = _new_rows()
    raw = encode_counter_checkpoint(rows)
    frame = json.loads(raw)
    if case == "missing_yub_run":
        frame["rows"] = [
            r
            for r in frame["rows"]
            if not (r[0].startswith("run:") and r[1]["attempts"][0][1] == "yubhub")
        ]
    elif case == "duplicate_hold":
        frame["cooldowns"].append(frame["cooldowns"][0])
    elif case == "wrong_cooldown":
        frame["cooldowns"][1][1] = {
            "until": (NOW + timedelta(seconds=59)).isoformat(),
            "reason": "http_429",
            "seconds": 59,
        }
    elif case == "unknown_source":
        frame["cooldowns"][1][0] = "jobseveryhour"
    elif case == "old_frame_new_state":
        frame = {"version": 1, "rows": frame["rows"]}
    elif case == "new_frame_old_state":
        frame = {
            "version": 3,
            "rows": json.loads(encode_counter_checkpoint(CounterCheckpointTests().rows()))["rows"],
            "cooldowns": [],
        }
    elif case == "wrong_order":
        frame["cooldowns"].reverse()
    elif case == "missing_current_request":
        state = next(r[1] for r in frame["rows"] if r[0] == "__state__")
        state["yub_requests"] += 1
    else:
        frame["cooldowns"].append(["jobseveryhour", frame["cooldowns"][0][1], NOW.isoformat()])
    with pytest.raises(ValueError):
        decode_counter_checkpoint(_encode(frame).encode())
