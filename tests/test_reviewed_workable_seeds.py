"""Reviewed Workable board intake uses ordinary capped, mock-only discovery."""

from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from job_scout import source_discovery
from job_scout.production_registry import (
    WORKABLE_ALLOWED_BOARDS,
    ProductionSourceRegistry,
    ProductionTarget,
)
from job_scout.reviewed_workable_seeds import (
    REVIEWED_WORKABLE_CHECKED_AT,
    REVIEWED_WORKABLE_DISCOVERY_SOURCE,
    reviewed_candidate_values,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = REVIEWED_WORKABLE_CHECKED_AT
IDENTITIES = {f"workable:{board}" for board in WORKABLE_ALLOWED_BOARDS}


def _store(tmp_path):
    repo = SQLiteRepository(tmp_path / "db.sqlite")
    return repo, SourceDiscoveryStore(repo)


def _row(repo, identity):
    with repo.connect() as connection:
        row = connection.execute(
            "SELECT * FROM source_discovery_targets WHERE target_identity=?", (identity,)
        ).fetchone()
    return dict(row) if row else None


def _queue(store, current=NOW, static=()):
    return source_discovery._queue_reviewed_workable(
        store, base_target_identities=set(static), current=current,
    )


def test_exact_four_one_time_identity_witnesses_not_health(tmp_path):
    repo, store = _store(tmp_path)
    values = reviewed_candidate_values()
    assert {value["target_identity"] for value in values} == IDENTITIES
    assert len(values) == 4
    for value in values:
        board = value["coordinates"]["board"]
        assert value["observed_at"] == NOW
        assert value["discovered_url"] == f"https://apply.workable.com/{board}/"
        assert value["discovery_source"] == REVIEWED_WORKABLE_DISCOVERY_SOURCE
    assert _queue(store)["queued_candidates"] == 4
    assert store.admitted_targets(now=NOW) == []
    before = {identity: _row(repo, identity) for identity in IDENTITIES}
    assert all(row["latest_health_checked_at"] is None for row in before.values())
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 4
    assert _queue(store, NOW + timedelta(hours=1))["queued_candidates"] == 0
    assert {identity: _row(repo, identity) for identity in IDENTITIES} == before
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 4


def test_review_does_not_overwrite_existing_or_aliases(tmp_path):
    repo, store = _store(tmp_path)
    original = reviewed_candidate_values()[0]
    store.observe_candidates([{
        **original, "discovery_source": "fixture-existing",
        "observed_at": NOW - timedelta(hours=1),
    }])
    alias = {
        **reviewed_candidate_values()[1], "target_identity": "workable:LawnStarter",
        "coordinates": {"board": "LawnStarter"}, "discovery_source": "fixture-existing",
    }
    store.observe_candidates([alias])
    existing = _row(repo, "workable:flosum")
    summary = _queue(store, static={"workable:Methods"})
    assert summary["queued_candidates"] == 1
    assert summary["case_alias_held"] == 2
    assert summary["already_known"] == 1
    assert _row(repo, "workable:flosum") == existing
    assert _row(repo, "workable:lawnstarter") is None
    assert _row(repo, "workable:methods") is None


@pytest.mark.parametrize("field,changed", [
    ("source", "greenhouse"), ("target_identity", "workable:unreviewed"),
    ("coordinates", {"board": "unreviewed"}), ("company_hint", "Unreviewed"),
    ("observed_at", NOW - timedelta(days=1)),
    ("discovered_url", "https://example.com/"),
    ("discovery_source", "headcountlabs"),
])
def test_invalid_witness_rejected_atomically(tmp_path, field, changed):
    _, store = _store(tmp_path)
    values = reviewed_candidate_values()
    values[1] = {**values[1], field: changed}
    with pytest.raises(ValueError, match="exact public board witness"):
        store.observe_reviewed_workable_candidates(values)
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 0


def test_duplicate_witness_rejected(tmp_path):
    _, store = _store(tmp_path)
    values = reviewed_candidate_values()
    with pytest.raises(ValueError, match="exact public board witness"):
        store.observe_reviewed_workable_candidates([values[0], values[0]])
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 0


def test_review_age_and_first_probe_expiry(tmp_path):
    _, store = _store(tmp_path)
    assert _queue(store, NOW - timedelta(seconds=1))["status"] == "review_not_current"
    assert _queue(store)["queued_candidates"] == 4
    before = NOW + timedelta(hours=48, seconds=-1)
    assert len(store.health_candidates(now=before, limit=5)) == 4
    assert _queue(store, NOW + timedelta(hours=48))["status"] == "review_not_current"
    assert store.health_candidates(now=before + timedelta(seconds=1), limit=5) == []
    assert store.health_candidates(now=before, limit=5,
                                   reviewed_authority_as_of=before + timedelta(seconds=1)) == []


def test_failed_reviewed_workable_stays_held_after_expiry_unless_independently_discovered(tmp_path):
    _, store = _store(tmp_path)
    _queue(store)
    store.record_health(
        target_identity="workable:flosum", checked_at=NOW,
        result={"classification": "rate_limited", "request_count": 1, "http_status": 429},
    )
    store.record_health(
        target_identity="workable:lawnstarter", checked_at=NOW,
        result={"classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True},
    )
    within = store.health_candidates(now=NOW + timedelta(hours=36), limit=10)
    failed = next(row for row in within if row["target_identity"] == "workable:flosum")
    assert failed["reviewed_first_discovered_at"] == NOW.isoformat()
    after = NOW + timedelta(hours=49)
    picked = store.health_candidates(now=after, limit=10)
    assert {row["target_identity"] for row in picked} == {"workable:lawnstarter"}
    assert "reviewed_first_discovered_at" not in picked[0]
    value = reviewed_candidate_values()[0]
    store.observe_candidates([{
        **value, "discovery_source": "fixture-independent", "observed_at": after,
        "discovered_url": "https://apply.workable.com/flosum/j/WORKABLE001",
    }])
    picked = store.health_candidates(now=after, limit=10)
    assert {row["target_identity"] for row in picked} == {"workable:flosum", "workable:lawnstarter"}


def test_current_reviewed_workable_gets_first_probe_turn_without_more_checks(tmp_path):
    _, store = _store(tmp_path)
    current = NOW + timedelta(hours=12)
    urgent_at = current - timedelta(hours=43)
    ordinary_at = NOW - timedelta(hours=1)
    urgent_ids, ordinary_ids = [], []
    values, results = [], []
    for index in range(319):
        board = f"Fixture{index:03d}"
        url = f"https://jobs.smartrecruiters.com/{board}/744000100000001-software-engineer"
        candidate = source_discovery.candidate_from_url(url)
        assert candidate is not None
        identity = candidate["target_identity"]
        urgent = index < 299
        values.append({
            **candidate,
            "discovery_source": "commoncrawl-cdx", "crawl_id": "fixture",
            "query_id": "smartrecruiters", "captured_at": "20270101000000",
            "discovered_url": url, "observed_at": urgent_at if urgent else ordinary_at,
        })
        if urgent:
            urgent_ids.append(identity)
            results.append((identity, urgent_at, {
                "classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True,
            }))
        else:
            ordinary_ids.append(identity)
    store.observe_candidates(values)
    store.record_health_batch(results)
    assert _queue(store, current)["queued_candidates"] == 4

    strict = store.health_candidates(now=current, limit=299)
    tail = store.health_candidates(
        now=current, limit=299, rotate_saturated_ordinary=True,
    )
    ordinary = store.health_candidates(
        now=current, limit=299, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True,
    )
    assert len(strict) == len(tail) == len(ordinary) == 299
    assert [row["target_identity"] for row in strict] == urgent_ids
    assert [row["target_identity"] for row in tail if row["health_selection_reason"] == "new_candidate"] == ordinary_ids[:14]
    assert [row["target_identity"] for row in ordinary if row["health_selection_reason"] == "expiry_guard"] == urgent_ids[:285]
    fresh = [row["target_identity"] for row in ordinary if row["health_selection_reason"] == "new_candidate"]
    assert fresh == sorted(IDENTITIES) + ordinary_ids[:10]
    assert len({row["target_identity"] for row in ordinary}) == 299
    assert IDENTITIES <= {row["target_identity"] for row in ordinary[:80]}

    # Smaller allowances still cap selection at the existing first-probe share.
    small = store.health_candidates(
        now=current, limit=3, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True,
    )
    assert len(small) == 3
    assert [row["target_identity"] for row in small if row["health_selection_reason"] == "new_candidate"] == sorted(IDENTITIES)[:1]

    # The source gate cannot be bypassed through the priority order.
    baseline_held = store.health_candidates(
        now=current, limit=299, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True, reviewed_baseline_matches={"workable:methods"},
    )
    assert "workable:methods" not in {row["target_identity"] for row in baseline_held}
    assert len(baseline_held) == 299
    store.observe_candidates([{
        **reviewed_candidate_values()[1], "target_identity": "workable:LawnStarter",
        "coordinates": {"board": "LawnStarter"}, "discovery_source": "fixture-independent",
        "observed_at": current,
    }])
    aliased = store.health_candidates(
        now=current, limit=299, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True,
    )
    assert "workable:lawnstarter" not in {row["target_identity"] for row in aliased}
    assert len(aliased) == 299
    expired = store.health_candidates(
        now=NOW + timedelta(hours=48), limit=299, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True,
    )
    assert len(expired) == 299
    assert not IDENTITIES.intersection(row["target_identity"] for row in expired)
    assert not any(target.target_identity in IDENTITIES for target in store.admitted_targets(now=current))


def test_ordinary_run_probes_only_existing_budget_and_requires_real_health(tmp_path, monkeypatch):
    _, store = _store(tmp_path)
    base = ProductionSourceRegistry(
        registry_id="base", target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64, health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"greenhouse": 1},
        targets=[ProductionTarget(target_identity="greenhouse:existing",
                                  source="greenhouse", coordinates={"board": "existing"},
                                  company_hint="Existing")],
    )
    base_path = tmp_path / "registry.json"
    base_path.write_text(base.model_dump_json())
    calls = []
    original_client = httpx.Client

    def respond(request):
        assert request.method == "GET" and request.url.host == "apply.workable.com"
        board = request.url.path.rsplit("/", 1)[-1]
        calls.append(board)
        assert request.url.path.startswith("/api/v1/widget/accounts/")
        if board == "flosum":
            return httpx.Response(200, json={"jobs": [{"shortcode": "WORKABLE001", "title": "Software Engineer"}]})
        return httpx.Response(429)

    monkeypatch.setattr(source_discovery.httpx, "Client",
                        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))
    common = {
        "database": tmp_path / "db.sqlite", "base_registry_path": base_path,
        "max_health_checks": 2, "enable_headcountlabs": False, "now": NOW,
        "discovery_factory": lambda *args, **kwargs: SimpleNamespace(
            discover=lambda **kwargs: {"queries_failed": 0, "queries": []}
        ),
        "health_delay_seconds": 0,
    }
    # No ordinary runtime authority means the scoped path never seeds Workable.
    scoped = source_discovery.run_once(output=tmp_path / "scoped.json", **common)
    assert "reviewed_workable" not in scoped
    assert not calls and store.summary(now=NOW)["discovery_evidence_rows"] == 0

    result = source_discovery.run_once(
        output=tmp_path / "ordinary.json", ordinary_runtime_budget_seconds=60, **common,
    )
    assert result["reviewed_workable"]["queued_candidates"] == 4
    assert result["health"]["checked"] == 2
    assert calls == ["flosum", "lawnstarter"]
    assert {target.target_identity for target in store.admitted_targets(now=NOW)} == {"workable:flosum"}
    assert result["health"]["classifications"] == {"active": 1, "rate_limited": 1}
    assert result["health"]["newly_admitted"] == 1
    assert {row["target_identity"] for row in store.health_candidates(now=NOW, limit=5)} == {
        "workable:methods", "workable:moneyfarm",
    }
