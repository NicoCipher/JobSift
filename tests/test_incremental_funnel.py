"""Per-provider 12-ATS incremental funnel matrix, contract guards, and before/after replay."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from job_scout.incremental_funnel import (
    ADAPTER_CONTRACTS,
    TWELVE_ATS_PROVIDERS,
    BoardCheckpoint,
    IncrementalCheckpointStore,
    IncrementalFunnel,
    PostingCheckpointRecord,
    PostingSnapshot,
    digest_content,
    discover_registered_providers,
    validate_adapter_contracts,
)
from job_scout.shard_collection import default_collector_factory

T0 = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)
T3 = T0 + timedelta(hours=3)


def _snap(
    pid: str,
    pub: str | None,
    desc: str,
    *,
    title: str = "Software Engineer",
    payload_bytes: int = 2400,
) -> PostingSnapshot:
    return PostingSnapshot(
        posting_id=pid,
        publication_token=pub,
        content_sha256=digest_content(title, desc),
        title=title,
        payload_bytes=payload_bytes,
    )


def test_all_12_registered_providers_satisfy_mandatory_adapter_contract() -> None:
    discovered = discover_registered_providers(Path("."))
    assert set(TWELVE_ATS_PROVIDERS).issubset(discovered)
    validated = validate_adapter_contracts(discovered)
    assert set(TWELVE_ATS_PROVIDERS).issubset(validated)

    # Guard must reject unregistered providers, bypassing adapters, missing notes, and unsafe promotion.
    with pytest.raises(ValueError, match="unregistered adapter contract"):
        validate_adapter_contracts(("future_unregistered_ats",))

    with pytest.raises(ValueError, match="bypasses shared incremental funnel"):
        bad = dict(ADAPTER_CONTRACTS)
        bad["greenhouse"] = replace(bad["greenhouse"], uses_shared_funnel=False)
        validate_adapter_contracts(("greenhouse",), contracts=bad)

    with pytest.raises(ValueError, match="missing explicit exception_note"):
        bad = dict(ADAPTER_CONTRACTS)
        bad["ashby"] = replace(bad["ashby"], exception_note=None)
        validate_adapter_contracts(("ashby",), contracts=bad)

    with pytest.raises(ValueError, match="review_only provider cannot write production storage"):
        bad = dict(ADAPTER_CONTRACTS)
        bad["personio"] = replace(bad["personio"], storage_policy="delta_only")
        validate_adapter_contracts(("personio",), contracts=bad)

    with pytest.raises(KeyError):
        default_collector_factory("future_unregistered_ats")


@pytest.mark.parametrize("provider", TWELVE_ATS_PROVIDERS)
def test_per_provider_incremental_matrix(provider: str, tmp_path: Path) -> None:
    contract = ADAPTER_CONTRACTS[provider]
    store = IncrementalCheckpointStore()
    funnel = IncrementalFunnel(store)
    board = "sample-co"
    pub_old = (T0 - timedelta(hours=10)).isoformat()
    pub_repost = (T2 - timedelta(minutes=30)).isoformat()

    # 1. Cold run: two active postings discovered, compact checkpoint written (no full description).
    d1 = funnel.apply_board_observation(
        provider,
        board,
        snapshots=[
            _snap("p1", pub_old, "Long description text for posting one " * 40),
            _snap("p2", pub_old, "Long description text for posting two " * 40),
        ],
        complete=True,
        http_status=200,
        response_headers={"ETag": '"v1"', "Last-Modified": "Wed, 23 Dec 2026 08:00:00 GMT"},
        observed_at=T0,
        bytes_transferred=4800,
    )
    assert d1.new_ids == ("p1", "p2")
    assert d1.closed_ids == ()
    checkpoint_bytes = store.export_bytes()
    assert b"Long description text" not in checkpoint_bytes

    # Cross-run restore (matching #257 artifact handoff without Neon).
    ckpt_path = tmp_path / f"{provider}.json"
    store.save_atomic(ckpt_path)
    restored = IncrementalCheckpointStore.load(ckpt_path)
    funnel2 = IncrementalFunnel(restored)

    # 2. Unchanged run: conditional headers sent when supported; 304 produces 0 writes and 0 closures.
    plan = funnel2.plan_board_request(provider, board)
    assert plan["fetch_mode"] == contract.fetch_mode
    if contract.supports_conditional_http:
        assert plan["headers"]["If-None-Match"] == '"v1"'
        d_304 = funnel2.apply_board_observation(
            provider,
            board,
            snapshots=[],
            complete=True,
            http_status=304,
            observed_at=T1,
            bytes_transferred=0,
        )
        assert d_304.not_modified is True
        assert d_304.storage_writes_needed == 0
        assert d_304.closed_ids == ()
    else:
        assert plan["headers"] == {}

    # 2b. Even on 200 with unchanged content, 0 storage writes are emitted.
    d_same = funnel2.apply_board_observation(
        provider,
        board,
        snapshots=[
            _snap("p1", pub_old, "Long description text for posting one " * 40),
            _snap("p2", pub_old, "Long description text for posting two " * 40),
        ],
        complete=True,
        http_status=200,
        observed_at=T1,
        bytes_transferred=4800,
    )
    assert d_same.unchanged_ids == ("p1", "p2")
    assert d_same.storage_writes_needed == 0

    # 3. Generic edit (content changes, publication date does NOT advance) is NOT a repost!
    d_edit = funnel2.apply_board_observation(
        provider,
        board,
        snapshots=[
            _snap("p1", pub_old, "Edited typo in description " * 40),
            _snap("p2", pub_old, "Long description text for posting two " * 40),
        ],
        complete=True,
        http_status=200,
        observed_at=T1 + timedelta(minutes=15),
        bytes_transferred=4800,
    )
    assert d_edit.edited_not_repost_ids == ("p1",)
    assert d_edit.republished_ids == ()
    assert d_edit.storage_writes_needed == (0 if contract.activation_tier == "review_only" else 1)

    # 4. Partial / failed fetch NEVER closes active postings.
    d_partial = funnel2.apply_board_observation(
        provider,
        board,
        snapshots=[_snap("p1", pub_old, "Edited typo in description " * 40)],
        complete=False,
        http_status=200,
        observed_at=T1 + timedelta(minutes=30),
        bytes_transferred=2400,
    )
    assert d_partial.closed_ids == ()
    d_429 = funnel2.apply_board_observation(
        provider,
        board,
        snapshots=[],
        complete=False,
        http_status=429,
        observed_at=T1 + timedelta(minutes=35),
        bytes_transferred=0,
    )
    assert d_429.closed_ids == ()

    # 5. Complete delta run: p1 genuine repost, p2 closed, p3 new!
    d_delta = funnel2.apply_board_observation(
        provider,
        board,
        snapshots=[
            _snap("p1", pub_repost, "Edited typo in description " * 40),
            _snap("p3", pub_repost, "Brand new role description"),
        ],
        complete=True,
        http_status=200,
        observed_at=T2,
        bytes_transferred=3200,
    )
    assert d_delta.republished_ids == ("p1",)
    assert d_delta.closed_ids == ("p2",)
    assert d_delta.new_ids == ("p3",)

    payload = funnel2.storage_write_payload(
        d_delta,
        {"p1": {"id": "p1"}, "p3": {"id": "p3"}},
        observed_at=T2,
    )
    if contract.activation_tier == "review_only":
        assert d_delta.storage_writes_needed == 0
        assert payload["upsert_jobs"] == []
        assert payload["close_events"] == []
    else:
        assert d_delta.storage_writes_needed == 3
        assert len(payload["upsert_jobs"]) == 2
        assert payload["close_events"][0]["source_job_id"] == "p2"


def test_checkpoint_checksum_tamper_rejected() -> None:
    store = IncrementalCheckpointStore()
    store.put(
        IncrementalFunnel(store).checkpoints.get("greenhouse", "x")
        or _make_empty_checkpoint()
    )
    raw = json.loads(store.export_bytes().decode("utf-8"))
    raw["payload"]["boards"]["greenhouse:x"]["etag"] = '"tampered"'
    with pytest.raises(ValueError, match="checksum mismatch"):
        IncrementalCheckpointStore.from_bytes(json.dumps(raw).encode("utf-8"))



def test_checkpoint_omits_only_reader_defaults_and_preserves_legacy_v1() -> None:
    active = PostingCheckpointRecord(
        pub=T0.isoformat(), sig="digest", status="active", first_seen=T0.isoformat(),
        last_seen=T1.isoformat(), rev="revision", highest_pub=T1.isoformat(),
    )
    closed = PostingCheckpointRecord(
        pub=None, sig="", status="closed", first_seen=T0.isoformat(),
        last_seen=T2.isoformat(), highest_pub=T1.isoformat(),
    )
    board = BoardCheckpoint(provider="ashby", board_id="sample", etag='"v1"',
                            postings={"active-id": active, "closed-id": closed})
    # Build an actual pre-change schema-v1 envelope, including redundant defaults.
    old_board = board.to_dict()
    old_board["postings"] = {
        pid: {k: v for k, v in asdict(rec).items() if k not in {"rev", "highest_pub"} or v is not None}
        for pid, rec in board.postings.items()
    }
    payload = {"schema_version": 1, "boards": {"ashby:sample": old_board}}
    def canonical(obj):
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    old_bytes = canonical({"sha256": hashlib.sha256(canonical(payload)).hexdigest(), "payload": payload})
    store = IncrementalCheckpointStore.from_bytes(old_bytes)
    compact = store.export_bytes()
    # The existing v1 board representation still preserves the old defaults.
    records = board.to_dict()["postings"]
    assert "status" not in records["active-id"]
    assert "pub" not in records["closed-id"] and "sig" not in records["closed-id"]
    assert records["closed-id"]["status"] == "closed"
    assert records["closed-id"]["highest_pub"] == T1.isoformat()
    encoded = json.loads(compact)["payload"]
    assert encoded["schema_version"] == 2
    compact_board = encoded["boards"]["ashby:sample"]
    assert compact_board["timestamps"] == sorted({T0.isoformat(), T1.isoformat(), T2.isoformat()})
    assert compact_board["postings"]["closed-id"][2] == 1
    assert compact_board["timestamps"][compact_board["postings"]["closed-id"][6]] == T1.isoformat()
    assert IncrementalCheckpointStore.from_bytes(compact).export_bytes() == compact
    assert IncrementalCheckpointStore.from_bytes(compact).get("ashby", "sample") == board


def test_checkpoint_compaction_fits_tombstone_history_without_relaxing_cap(tmp_path: Path) -> None:
    # Shape observed in a scheduled inventory: many closed posting identities
    # with absent pub/sig, alongside active and otherwise non-default records.
    tombstone = PostingCheckpointRecord(None, "", "closed", T0.isoformat(), T1.isoformat())
    active = PostingCheckpointRecord(T0.isoformat(), "digest", "active", T0.isoformat(), T2.isoformat())
    board = BoardCheckpoint(provider="greenhouse", board_id="large", postings={
        **{f"closed-{i}": tombstone for i in range(1000)}, "active": active,
    })
    store = IncrementalCheckpointStore()
    store.put(board)
    compact = store.export_bytes()
    legacy = board.to_dict()
    legacy["postings"] = {pid: {k: v for k, v in asdict(rec).items()
                                if k not in {"rev", "highest_pub"} or v is not None}
                            for pid, rec in board.postings.items()}
    old_payload = {"schema_version": 1, "boards": {"greenhouse:large": legacy}}
    old_body = json.dumps(old_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    old_size = len(json.dumps({"sha256": hashlib.sha256(old_body).hexdigest(), "payload": old_payload},
                              sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    assert old_size > len(compact) + 10_000
    capped = IncrementalCheckpointStore(max_bytes=len(compact))
    capped.put(board)
    path = tmp_path / "checkpoint.json"
    assert capped.save_atomic(path) == len(compact)
    assert IncrementalCheckpointStore.load(path, max_bytes=len(compact)).get("greenhouse", "large") == board
    capped.max_bytes -= 1
    with pytest.raises(ValueError, match="checkpoint exceeds bounded cap"):
        capped.save_atomic(path)
    assert path.read_bytes() == compact


@pytest.mark.parametrize("field,bad", [(0, -1), (3, 99), (4, True), (2, 2), (5, 5), (6, 99)])
def test_compact_checkpoint_invalid_records_rejected_even_with_valid_checksum(field, bad) -> None:
    board = BoardCheckpoint(provider="ashby", board_id="x", postings={
        "p": PostingCheckpointRecord(T0.isoformat(), "sig", "active", T0.isoformat(), T1.isoformat(),
                                      rev="revision", highest_pub=T2.isoformat()),
    })
    store = IncrementalCheckpointStore()
    store.put(board)
    envelope = json.loads(store.export_bytes())
    payload = envelope["payload"]
    payload["boards"]["ashby:x"]["postings"]["p"][field] = bad
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    envelope["sha256"] = hashlib.sha256(body).hexdigest()
    with pytest.raises(ValueError, match="checkpoint"):
        IncrementalCheckpointStore.from_bytes(json.dumps(envelope).encode())



def test_compact_checkpoint_duplicate_timestamp_table_and_unknown_version_rejected() -> None:
    store = IncrementalCheckpointStore()
    store.put(BoardCheckpoint(provider="ashby", board_id="x", postings={
        "p": PostingCheckpointRecord(None, "", "closed", T0.isoformat(), T0.isoformat()),
    }))
    for mutation, message in (("duplicate", "compact postings"), ("version", "unsupported checkpoint")):
        envelope = json.loads(store.export_bytes())
        payload = envelope["payload"]
        if mutation == "duplicate":
            payload["boards"]["ashby:x"]["timestamps"].append(T0.isoformat())
        else:
            payload["schema_version"] = 3
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        envelope["sha256"] = hashlib.sha256(body).hexdigest()
        with pytest.raises(ValueError, match=message):
            IncrementalCheckpointStore.from_bytes(json.dumps(envelope).encode())


def test_compact_checkpoint_preserves_default_strings_and_all_optional_evidence() -> None:
    board = BoardCheckpoint(provider="ashby", board_id="x", postings={
        "empty": PostingCheckpointRecord(None, "", "closed", "", ""),
        "legacy": PostingCheckpointRecord("", "", "active", "", "", rev="", highest_pub=""),
        "non-default": PostingCheckpointRecord(T0.isoformat(), "hash", "active", T0.isoformat(),
                                               T1.isoformat(), "rev", T2.isoformat()),
    })
    store = IncrementalCheckpointStore()
    store.put(board)
    assert IncrementalCheckpointStore.from_bytes(store.export_bytes()).boards == store.boards


def _make_empty_checkpoint():
    from job_scout.incremental_funnel import BoardCheckpoint

    return BoardCheckpoint(provider="greenhouse", board_id="x", etag='"v1"')


def test_before_after_workload_replay_proves_quantified_savings() -> None:
    """Replay 200 postings across 5 boards over 4 rounds: unchanged, edit, new/repost/close."""
    boards = [
        ("greenhouse", f"gh-{i}", True) for i in range(3)
    ] + [
        ("ashby", "ab-1", True),
        ("workday", "wd-1", False),
    ]
    pub_init = (T0 - timedelta(hours=8)).isoformat()
    pub_repost = (T2 - timedelta(minutes=15)).isoformat()
    full_desc = "Full role description payload. " * 120  # ~3.7 KB per posting
    index_bytes_per_job = 180
    detail_bytes_per_job = len(full_desc) + 400

    # Round datasets: 40 postings per board (200 total active initially).
    def round_data(round_idx: int) -> dict[str, list[PostingSnapshot]]:
        out: dict[str, list[PostingSnapshot]] = {}
        for _, bid, _ in boards:
            snaps = []
            for j in range(40):
                pid = f"{bid}-p{j:02d}"
                if round_idx == 2 and j == 0:
                    # Generic edit on p00 (same publication timestamp -> NOT repost).
                    snaps.append(_snap(pid, pub_init, full_desc + " (typo fixed)", payload_bytes=detail_bytes_per_job))
                elif round_idx == 3 and j == 0:
                    # Genuine repost on p00 (newer employer publication timestamp).
                    snaps.append(_snap(pid, pub_repost, full_desc, payload_bytes=detail_bytes_per_job))
                elif round_idx == 3 and j == 39:
                    # Closed posting (absent from complete fetch).
                    continue
                else:
                    snaps.append(_snap(pid, pub_init, full_desc, payload_bytes=detail_bytes_per_job))
            if round_idx == 3:
                # One genuinely new posting per board.
                snaps.append(_snap(f"{bid}-p99", pub_repost, full_desc, payload_bytes=detail_bytes_per_job))
            out[bid] = snaps
        return out

    # BEFORE (full repeated inventory processing into Neon on every round 1..3 after seed round 0)
    before_http_reqs = 0
    before_http_bytes = 0
    before_neon_writes = 0
    before_neon_bytes_written = 0
    before_qualified_r3 = 0
    before_closed_r3 = 0

    # AFTER (shared incremental funnel + conditional 304 + delta-only Neon writes)
    after_store = IncrementalCheckpointStore()
    after_funnel = IncrementalFunnel(after_store)
    after_http_reqs = 0
    after_http_bytes = 0
    after_neon_writes = 0
    after_neon_bytes_written = 0
    after_qualified_r3 = 0
    after_closed_r3 = 0
    after_generic_edit_reposts = 0

    # Seed round 0 (both pay cold-start load).
    r0 = round_data(0)
    for src, bid, _ in boards:
        after_funnel.apply_board_observation(
            src,
            bid,
            snapshots=r0[bid],
            complete=True,
            http_status=200,
            response_headers={"ETag": f'"{bid}-v0"'},
            observed_at=T0,
            bytes_transferred=len(r0[bid]) * index_bytes_per_job,
        )

    # Steady-state rounds 1 (unchanged), 2 (generic edit), 3 (new + genuine repost + closed).
    for r_idx, ts in ((1, T1), (2, T2), (3, T3)):
        data = round_data(r_idx)
        for src, bid, supports_304 in boards:
            # BEFORE: fetches full inventory + writes every posting to Neon every round.
            before_http_reqs += 1
            before_http_bytes += len(data[bid]) * detail_bytes_per_job
            before_neon_writes += len(data[bid])
            before_neon_bytes_written += len(data[bid]) * detail_bytes_per_job
            if r_idx == 3:
                before_qualified_r3 += 2  # 1 new + 1 genuine repost per board
                before_closed_r3 += 1  # 1 closed per board

            # AFTER: conditional request if unchanged & supported; else smallest index + delta-only writes.
            after_http_reqs += 1
            if r_idx == 1 and supports_304:
                delta = after_funnel.apply_board_observation(
                    src,
                    bid,
                    snapshots=[],
                    complete=True,
                    http_status=304,
                    observed_at=ts,
                    bytes_transferred=0,
                )
            else:
                contract = ADAPTER_CONTRACTS[src]
                per_job = detail_bytes_per_job if contract.requires_board_fetch else index_bytes_per_job
                idx_bytes = len(data[bid]) * per_job
                delta = after_funnel.apply_board_observation(
                    src,
                    bid,
                    snapshots=data[bid],
                    complete=True,
                    http_status=200,
                    response_headers={"ETag": f'"{bid}-v{r_idx}"'},
                    observed_at=ts,
                    bytes_transferred=idx_bytes,
                )
                after_http_bytes += idx_bytes
                # Fetch full detail ONLY for genuinely new/republished IDs where detail endpoint exists.
                if contract.supports_single_posting_detail:
                    after_http_reqs += len(delta.detail_ids_to_fetch)
                    after_http_bytes += len(delta.detail_ids_to_fetch) * detail_bytes_per_job
            after_neon_writes += delta.storage_writes_needed
            after_neon_bytes_written += (
                (len(delta.new_ids) + len(delta.republished_ids) + len(delta.edited_not_repost_ids)) * detail_bytes_per_job
                + len(delta.closed_ids) * 140
            )
            after_generic_edit_reposts += len(delta.edited_not_repost_ids) and len(delta.republished_ids)
            if r_idx == 3:
                after_qualified_r3 += len(delta.new_ids) + len(delta.republished_ids)
                after_closed_r3 += len(delta.closed_ids)

    # Identical qualifying outcomes and closed-job detection; massive Neon & byte savings!
    assert after_qualified_r3 == before_qualified_r3 == 10
    assert after_closed_r3 == before_closed_r3 == 5
    assert after_generic_edit_reposts == 0
    assert after_neon_writes == 20  # including edits that can affect eligibility
    assert before_neon_writes == 600
    assert after_http_bytes < before_http_bytes * 0.25
    assert after_neon_bytes_written < before_neon_bytes_written * 0.05
    # Compact checkpoint for 200 postings stays tiny (< 40 KB, zero descriptions).
    assert len(after_store.export_bytes()) < 40_000


def test_publication_correction_keeps_observed_date_without_false_repost(tmp_path):
    recent = (T0 - timedelta(hours=3)).isoformat()
    older = (T0 - timedelta(days=4)).isoformat()
    later = (T2 - timedelta(minutes=1)).isoformat()
    path = tmp_path / "corrected-publication.json"
    store = IncrementalCheckpointStore()
    funnel = IncrementalFunnel(store)

    def observe(funnel, posted, at):
        return funnel.apply_board_observation(
            "ashby", "sample", snapshots=[_snap("p", posted, "Same vacancy")],
            complete=True, observed_at=at, full_payload=True,
        )

    assert observe(funnel, recent, T0).new_ids == ("p",)
    corrected = observe(funnel, older, T1)
    assert corrected.edited_not_repost_ids == ("p",)
    assert not corrected.republished_ids
    record = store.get("ashby", "sample").postings["p"]
    assert (record.pub, record.highest_pub) == (older, recent)
    store.save_atomic(path)
    store = IncrementalCheckpointStore.load(path)
    funnel = IncrementalFunnel(store)
    missing = observe(funnel, None, T1 + timedelta(minutes=1))
    assert not missing.republished_ids
    record = store.get("ashby", "sample").postings["p"]
    assert record.pub is None and record.highest_pub == recent
    restored = observe(funnel, recent, T1 + timedelta(minutes=2))
    assert restored.edited_not_repost_ids == ("p",)
    assert not restored.republished_ids
    confirmed = observe(funnel, later, T2)
    assert confirmed.republished_ids == ("p",)
    record = store.get("ashby", "sample").postings["p"]
    assert record.pub == later and record.highest_pub is None
