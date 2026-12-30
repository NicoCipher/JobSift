import json
from datetime import timedelta

import httpx
import pytest

from job_scout import source_discovery
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.reviewed_greenhouse_seeds import (
    REVIEWED_GREENHOUSE_CHECKED_AT,
    REVIEWED_GREENHOUSE_SEEDS,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = REVIEWED_GREENHOUSE_CHECKED_AT
EXPECTED = {
    "greenhouse:turnkeycareers",
    "greenhouse:keebo",
    "greenhouse:caylent",
    "greenhouse:coalition",
    "greenhouse:datagrail",
}


def _known(store, slug, when):
    url = f"https://job-boards.greenhouse.io/{slug}/jobs/123456"
    candidate = source_discovery.candidate_from_url(url)
    assert candidate is not None
    store.observe_candidate(
        **candidate,
        discovery_source="fixture-existing",
        crawl_id="fixture-existing",
        query_id="fixture-existing",
        captured_at="20261212000000",
        discovered_url=url,
        observed_at=when,
    )


def _row(repo, identity):
    with repo.connect() as db:
        row = db.execute(
            "SELECT * FROM source_discovery_targets WHERE target_identity=?", (identity,)
        ).fetchone()
    return dict(row)


def _registry():
    return ProductionSourceRegistry(
        registry_id="base",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"greenhouse": 1},
        targets=[
            ProductionTarget(
                target_identity="greenhouse:fixture-static",
                source="greenhouse",
                coordinates={"board": "fixture-static"},
                company_hint="fixture-static",
            )
        ],
    )


def test_review_list_is_five_exact_greenhouse_posting_routes():
    assert {seed.identity for seed in REVIEWED_GREENHOUSE_SEEDS} == EXPECTED
    assert len(REVIEWED_GREENHOUSE_SEEDS) == 5
    for seed in REVIEWED_GREENHOUSE_SEEDS:
        assert seed.employer_careers_url.startswith("https://")
        candidate = source_discovery.candidate_from_url(seed.posting_url)
        assert candidate is not None and candidate["target_identity"] == seed.identity


def test_seed_leaves_static_and_already_known_routes_and_evidence_untouched(tmp_path):
    repo = SQLiteRepository(tmp_path / "reviewed.sqlite")
    store = SourceDiscoveryStore(repo)
    _known(store, "keebo", NOW - timedelta(hours=12))
    prior = _row(repo, "greenhouse:keebo")
    static = {"greenhouse:turnkeycareers"}

    first = source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=static, current=NOW + timedelta(minutes=10)
    )
    assert [first[k] for k in ("queued_candidates", "already_static", "already_known")] == [3, 1, 1]
    assert store.admitted_targets(now=NOW) == []
    assert _row(repo, "greenhouse:keebo") == prior
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 4
    witness = next(seed for seed in REVIEWED_GREENHOUSE_SEEDS if seed.board == "coalition")
    with repo.connect() as db:
        evidence = db.execute(
            "SELECT discovered_url,query_id,observed_at FROM source_discovery_evidence "
            "WHERE target_identity=?", (witness.identity,)
        ).fetchone()
    assert evidence["observed_at"] == NOW.isoformat()
    assert evidence["query_id"] == witness.employer_careers_url
    assert evidence["discovered_url"] == witness.posting_url

    repeat = source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=static, current=NOW + timedelta(hours=1)
    )
    assert [repeat[k] for k in ("queued_candidates", "already_static", "already_known")] == [0, 1, 4]
    assert _row(repo, "greenhouse:keebo") == prior
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 4


@pytest.mark.parametrize("delta", [timedelta(minutes=-1), timedelta(hours=48)])
def test_future_or_expired_review_does_not_seed_or_refresh_authority(tmp_path, delta):
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "reviewed.sqlite"))
    result = source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=set(), current=NOW + delta
    )
    assert result["status"] == "review_not_current"
    assert result["queued_candidates"] == 0
    assert store.summary(now=NOW)["discovery_evidence_rows"] == 0
    assert store.admitted_targets(now=NOW) == []


@pytest.mark.parametrize("budget,age", [(301, 48), (300, 49)])
def test_opt_in_cannot_increase_check_budget_or_health_age(tmp_path, budget, age):
    with pytest.raises(ValueError, match="cannot increase"):
        source_discovery.run_once(
            database=tmp_path / "should-not-create.sqlite",
            base_registry_path=tmp_path / "unopened.json",
            output=tmp_path / "report.json",
            max_health_checks=budget,
            admission_max_age_hours=age,
            include_reviewed_greenhouse_v1=True,
            now=NOW,
        )
    assert not (tmp_path / "should-not-create.sqlite").exists()


def test_case_alias_in_frozen_or_existing_targets_is_held_without_rewrite(tmp_path):
    repo = SQLiteRepository(tmp_path / "reviewed.sqlite")
    store = SourceDiscoveryStore(repo)
    _known(store, "KeEbO", NOW - timedelta(minutes=15))
    alias_before = _row(repo, "greenhouse:KeEbO")

    result = source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities={"greenhouse:TurnkeyCareers"}, current=NOW
    )

    assert result["queued_candidates"] == 3
    assert result["case_alias_held"] == 2
    assert result["already_static"] == result["already_known"] == 0
    assert _row(repo, "greenhouse:KeEbO") == alias_before
    assert {r["target_identity"] for r in store.health_candidates(now=NOW, limit=10)} == {
        "greenhouse:KeEbO", "greenhouse:caylent", "greenhouse:coalition", "greenhouse:datagrail",
    }


def test_new_case_aliases_hold_first_reviewed_probe_after_enqueue(tmp_path):
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "reviewed.sqlite"))
    source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=set(), current=NOW
    )
    _known(store, "KeEbO", NOW + timedelta(minutes=1))

    picked = store.health_candidates(
        now=NOW + timedelta(minutes=1),
        limit=10,
        reviewed_baseline_matches={"greenhouse:turnkeycareers"},
    )

    assert {r["target_identity"] for r in picked} == {
        "greenhouse:KeEbO", "greenhouse:caylent", "greenhouse:coalition", "greenhouse:datagrail",
    }


def test_first_reviewed_only_probe_expires_without_changing_general_selection(tmp_path):
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "reviewed.sqlite"))
    source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=set(), current=NOW
    )
    before = NOW + timedelta(hours=48, seconds=-1)
    assert {r["target_identity"] for r in store.health_candidates(now=before, limit=10)} == EXPECTED
    assert store.health_candidates(now=before + timedelta(seconds=1), limit=10) == []
    # Eligibility is rechecked at real selection time, even when the ordinary
    # run's scheduling/context timestamp was captured before the boundary.
    assert store.health_candidates(
        now=before, limit=10, reviewed_authority_as_of=before + timedelta(seconds=1)
    ) == []

    _known(store, "fixture-old", NOW - timedelta(hours=72))
    _known(store, "datagrail", NOW + timedelta(hours=48))
    store.record_health(
        target_identity="greenhouse:coalition",
        checked_at=NOW + timedelta(hours=47),
        result={"classification": "rate_limited", "request_count": 1, "http_status": 429},
    )
    after = NOW + timedelta(hours=53)
    picked = store.health_candidates(now=after, limit=10)
    assert {r["target_identity"]: r["health_selection_reason"] for r in picked} == {
        "greenhouse:fixture-old": "new_candidate",
        "greenhouse:datagrail": "new_candidate",
        "greenhouse:coalition": "routine",
    }
    assert store.admitted_targets(now=after) == []


def test_manual_opt_in_uses_normal_urgent_order_cap_and_health_gate(tmp_path, monkeypatch):
    database = tmp_path / "reviewed.sqlite"
    repo = SQLiteRepository(database)
    store = SourceDiscoveryStore(repo)
    registry = tmp_path / "baseline.json"
    original = _registry().model_dump_json()
    registry.write_text(original)
    calls = []
    original_client = httpx.Client

    def respond(request):
        assert request.method == "GET" and request.url.host == "boards-api.greenhouse.io"
        assert request.url.params["content"] == "false"
        slug = request.url.path.split("/")[-2]
        calls.append(slug)
        if slug == "caylent":
            return httpx.Response(404)
        if slug == "datagrail":
            return httpx.Response(200, json={"jobs": []})
        assert slug in {"fixture-urgent", "coalition"}
        return httpx.Response(200, json={"jobs": [{"id": 123456}]})

    monkeypatch.setattr(source_discovery, "create_repository", lambda _path: repo)
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs
    ))
    options = {
        "database": database,
        "base_registry_path": registry,
        "output": tmp_path / "report.json",
        "max_health_checks": 2,
        "health_delay_seconds": 0,
        "skip_discovery": True,
    }

    off = source_discovery.run_once(**options, now=NOW)
    assert off["health"]["checked"] == 0 and calls == []
    assert "reviewed_seed" not in off and off["store"]["discovered_targets"] == 0
    _known(store, "fixture-urgent", NOW - timedelta(hours=44))
    store.record_health(
        target_identity="greenhouse:fixture-urgent",
        checked_at=NOW - timedelta(hours=43),
        result={
            "classification": "active",
            "current_postings": 1,
            "inventory_exact": True,
            "request_count": 1,
        },
    )

    first = source_discovery.run_once(**options, now=NOW, include_reviewed_greenhouse_v1=True)
    assert first["reviewed_seed"]["queued_candidates"] == 5
    assert first["reviewed_seed"]["case_alias_held"] == 0
    assert set(first["reviewed_seed"]["expected_identities"]) == EXPECTED
    assert first["reviewed_seed"]["probe_classifications"] == {"greenhouse:caylent": "invalid"}
    assert set(first["reviewed_seed"]["not_probed_identities"]) == EXPECTED - {"greenhouse:caylent"}
    assert first["reviewed_seed"]["newly_admitted_identities"] == []
    assert first["reviewed_seed"]["active_in_final_overlay"] == []
    assert first["health"]["checked"] == 2
    assert first["health"]["selection_reasons"] == {"expiry_guard": 1, "new_candidate": 1}
    assert first["health"]["newly_admitted"] == 0
    assert calls == ["fixture-urgent", "caylent"]
    assert _row(repo, "greenhouse:caylent")["latest_health_classification"] == "invalid"
    assert {row["target_identity"] for row in first["runtime_overlay"]["health_evidence"]} == {
        "greenhouse:fixture-urgent"
    }

    second = source_discovery.run_once(
        **options, now=NOW + timedelta(minutes=1), include_reviewed_greenhouse_v1=True
    )
    assert second["reviewed_seed"]["queued_candidates"] == 0
    assert second["reviewed_seed"]["already_known"] == 5
    assert second["reviewed_seed"]["probe_classifications"] == {
        "greenhouse:coalition": "active", "greenhouse:datagrail": "valid_empty",
    }
    assert second["reviewed_seed"]["newly_admitted_identities"] == ["greenhouse:coalition"]
    assert second["reviewed_seed"]["active_in_final_overlay"] == ["greenhouse:coalition"]
    assert second["health"]["checked"] == 2 and second["health"]["newly_admitted"] == 1
    assert calls == ["fixture-urgent", "caylent", "coalition", "datagrail"]
    assert _row(repo, "greenhouse:datagrail")["latest_health_classification"] == "valid_empty"
    assert {row["target_identity"] for row in second["runtime_overlay"]["health_evidence"]} == {
        "greenhouse:fixture-urgent", "greenhouse:coalition"
    }
    assert store.admitted_targets(now=NOW + timedelta(hours=49)) == []
    assert registry.read_text() == original
    assert json.loads(options["output"].read_text()) == second
    with repo.connect() as db:
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master")}
        for name in ("jobs", "daily_batches", "group_deliveries", "destination_observed_links"):
            if name in tables:
                assert db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0


def test_reviewed_first_probe_rechecks_local_clock_after_earlier_urgent_probe(
    tmp_path, monkeypatch
):
    database = tmp_path / "reviewed.sqlite"
    repo = SQLiteRepository(database)
    store = SourceDiscoveryStore(repo)
    registry = tmp_path / "baseline.json"
    registry.write_text(_registry().model_dump_json())
    deadline = NOW + timedelta(hours=48)
    clock = [deadline - timedelta(seconds=1)]
    source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=set(), current=NOW
    )
    _known(store, "fixture-urgent", clock[0] - timedelta(hours=44))
    store.record_health(
        target_identity="greenhouse:fixture-urgent",
        checked_at=clock[0] - timedelta(hours=43),
        result={
            "classification": "active", "request_count": 1,
            "current_postings": 1, "inventory_exact": True,
        },
    )
    calls = []
    original_client = httpx.Client

    def respond(request):
        slug = request.url.path.split("/")[-2]
        calls.append(slug)
        assert slug == "fixture-urgent"
        clock[0] = deadline
        return httpx.Response(200, json={"jobs": [{"id": 123456}]})

    monkeypatch.setattr(source_discovery, "create_repository", lambda _path: repo)
    monkeypatch.setattr(source_discovery, "utc_now", lambda: clock[0])
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs
    ))

    result = source_discovery.run_once(
        database=database, base_registry_path=registry, output=tmp_path / "report.json",
        max_health_checks=2, health_delay_seconds=0, skip_discovery=True,
    )
    assert calls == ["fixture-urgent"]
    assert result["health"]["checked"] == 1
    assert result["health"]["selection_reasons"] == {"expiry_guard": 1}
    assert result["health"]["expired_reviewed_before_probe"] == 1
    assert result["health"]["newly_admitted"] == 0
    assert _row(repo, "greenhouse:caylent")["latest_health_checked_at"] is None


@pytest.mark.parametrize("first_response", [429, 503, "network_error"])
def test_reviewed_retry_cannot_send_after_authority_expires(tmp_path, monkeypatch, first_response):
    database = tmp_path / "reviewed.sqlite"
    repo = SQLiteRepository(database)
    store = SourceDiscoveryStore(repo)
    registry = tmp_path / "baseline.json"
    registry.write_text(_registry().model_dump_json())
    deadline = NOW + timedelta(hours=48)
    clock = [deadline - timedelta(seconds=1)]
    source_discovery._queue_reviewed_greenhouse(
        store, base_target_identities=set(), current=NOW
    )
    calls = []
    original_client = httpx.Client

    def respond(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            clock[0] = deadline
            if first_response == "network_error":
                raise httpx.ConnectError("mock uncertainty", request=request)
            return httpx.Response(first_response)
        return httpx.Response(200, json={"jobs": [{"id": 123456}]})

    monkeypatch.setattr(source_discovery, "create_repository", lambda _path: repo)
    monkeypatch.setattr(source_discovery, "utc_now", lambda: clock[0])
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs
    ))

    result = source_discovery.run_once(
        database=database,
        base_registry_path=registry,
        output=tmp_path / "report.json",
        max_health_checks=1, health_delay_seconds=0, skip_discovery=True,
    )
    assert calls == ["https://boards-api.greenhouse.io/v1/boards/caylent/jobs?content=false"]
    assert result["health"]["checked"] == 0
    assert result["health"]["local_authorization_holds"] == {"claim_burned_or_unknown": 1}
    assert result["health"]["newly_admitted"] == 0
    assert _row(repo, "greenhouse:caylent")["latest_health_checked_at"] is None


@pytest.mark.parametrize(
    ("ordinary", "fixed_now", "retry", "cross_deadline"),
    [
        (False, False, False, True),  # authorized send; response finishes late
        (False, False, True, False),  # retry while authority remains valid
        (False, True, True, True),    # explicit fixture time is still fixed
        (True, False, True, True),    # normal previously admitted board retries
    ],
)
def test_first_probe_guard_preserves_authorized_request_and_normal_retry(
    tmp_path, monkeypatch, ordinary, fixed_now, retry, cross_deadline,
):
    database = tmp_path / "reviewed.sqlite"
    repo = SQLiteRepository(database)
    store = SourceDiscoveryStore(repo)
    registry = tmp_path / "baseline.json"
    registry.write_text(_registry().model_dump_json())
    deadline = NOW + timedelta(hours=48)
    near = deadline - timedelta(seconds=1)
    clock = [near]
    if ordinary:
        slug = "fixture-existing"
        _known(store, slug, near - timedelta(hours=44))
        store.record_health(
            target_identity=f"greenhouse:{slug}", checked_at=near - timedelta(hours=43),
            result={"classification": "active", "request_count": 1,
                    "current_postings": 1, "inventory_exact": True},
        )
    else:
        slug = "caylent"
        source_discovery._queue_reviewed_greenhouse(
            store, base_target_identities=set(), current=NOW,
        )
    calls = []
    original_client = httpx.Client

    def respond(request):
        calls.append(str(request.url))
        if len(calls) == 1 and cross_deadline:
            clock[0] = deadline
        if len(calls) == 1 and retry:
            return httpx.Response(429)
        return httpx.Response(200, json={"jobs": [{"id": 123456}]})

    monkeypatch.setattr(source_discovery, "create_repository", lambda _path: repo)
    monkeypatch.setattr(source_discovery, "utc_now", lambda: clock[0])
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    result = source_discovery.run_once(
        database=database, base_registry_path=registry, output=tmp_path / "report.json",
        max_health_checks=1, health_delay_seconds=0, skip_discovery=True,
        now=near if fixed_now else None,
    )
    assert calls == [f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"] * (
        2 if retry else 1
    )
    assert result["health"]["checked"] == 1
    assert result["health"]["classifications"] == {"active": 1}
    assert not result["health"].get("local_authorization_holds")
    assert _row(repo, f"greenhouse:{slug}")["latest_health_classification"] == "active"
    assert {target.target_identity for target in store.admitted_targets(now=deadline)} == {f"greenhouse:{slug}"}
