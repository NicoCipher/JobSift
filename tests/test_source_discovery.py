from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
)
from job_scout.source_discovery import (
    DISCOVERY_QUERIES,
    CommonCrawlDiscovery,
    DiscoveryQuery,
    SourceAdmissionProbe,
    candidate_from_url,
    main,
    overlay_admitted_targets,
    run_once,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore, _begin_write
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)


class _TransactionRecorder:
    def __init__(self, *, is_postgres: bool) -> None:
        self.is_postgres = is_postgres
        self.statements: list[str] = []

    def execute(self, statement: str):
        self.statements.append(statement)


def test_discovery_postgres_write_uses_scoped_transaction_lock() -> None:
    connection = _TransactionRecorder(is_postgres=True)

    _begin_write(connection)

    assert connection.statements == [
        "BEGIN",
        "SELECT pg_advisory_xact_lock(1246971974, 1)",
    ]
    assert "BEGIN IMMEDIATE" not in connection.statements


def test_discovery_sqlite_write_keeps_immediate_writer_lock() -> None:
    connection = _TransactionRecorder(is_postgres=False)

    _begin_write(connection)

    assert connection.statements == ["BEGIN IMMEDIATE"]


def _base_registry() -> ProductionSourceRegistry:
    target = ProductionTarget(
        target_identity="greenhouse:known",
        source="greenhouse",
        coordinates={"board": "known"},
        company_hint="known",
        health_current_postings=3,
        health_inventory_exact=True,
    )
    return ProductionSourceRegistry(
        registry_id="base",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at="2026-10-03T00:00:00Z",
        target_counts_by_source={"greenhouse": 1},
        targets=[target],
    )


def test_candidate_from_url_supports_all_production_provider_contracts() -> None:
    urls = {
        "greenhouse:acme": "https://job-boards.greenhouse.io/acme/jobs/123456",
        "greenhouse:legacy": "https://boards.greenhouse.io/legacy/jobs/123456",
        "ashby:acme": (
            "https://jobs.ashbyhq.com/acme/"
            "12345678-1234-1234-1234-123456789abc"
        ),
        "lever:global:acme": (
            "https://jobs.lever.co/acme/"
            "12345678-1234-1234-1234-123456789abc"
        ),
        "smartrecruiters:servicenow": (
            "https://jobs.smartrecruiters.com/ServiceNow/"
            "744000148862459-software-engineer"
        ),
        "workday:acme.wd1.myworkdayjobs.com:acme:External": (
            "https://acme.wd1.myworkdayjobs.com/en-US/External/job/"
            "Somewhere/Software-Engineer_R123"
        ),
    }
    for expected_identity, url in urls.items():
        candidate = candidate_from_url(url)
        assert candidate is not None
        assert candidate["target_identity"] == expected_identity

    assert candidate_from_url("https://example.com/jobs/123") is None


def test_discovery_store_requires_current_active_health_for_runtime_admission(
    tmp_path: Path,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    candidate = candidate_from_url(
        "https://jobs.smartrecruiters.com/ServiceNow/"
        "744000148862459-software-engineer"
    )
    assert candidate is not None

    inserted, evidence = store.observe_candidate(
        **candidate,
        discovery_source="commoncrawl-cdx",
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        captured_at="20261003120000",
        discovered_url=(
            "https://jobs.smartrecruiters.com/ServiceNow/"
            "744000148862459-software-engineer"
        ),
        observed_at=NOW,
    )
    assert inserted is True
    assert evidence is True

    duplicate = store.observe_candidate(
        **candidate,
        discovery_source="commoncrawl-cdx",
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        captured_at="20261003120000",
        discovered_url=(
            "https://jobs.smartrecruiters.com/ServiceNow/"
            "744000148862459-software-engineer"
        ),
        observed_at=NOW + timedelta(minutes=1),
    )
    assert duplicate == (False, False)
    assert store.admitted_targets(now=NOW) == []

    store.record_health(
        target_identity=candidate["target_identity"],
        checked_at=NOW,
        result={
            "classification": "active",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 707,
            "inventory_exact": True,
            "error": None,
        },
    )
    assert len(store.admitted_targets(now=NOW + timedelta(hours=47))) == 1
    assert store.admitted_targets(now=NOW + timedelta(hours=49)) == []

    store.record_health(
        target_identity=candidate["target_identity"],
        checked_at=NOW + timedelta(days=1),
        result={
            "classification": "valid_empty",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 0,
            "inventory_exact": True,
            "error": None,
        },
    )
    assert store.admitted_targets(now=NOW + timedelta(days=1)) == []


def test_runtime_overlay_dedupes_frozen_targets_and_hashes_dynamic_admission() -> None:
    base = _base_registry()
    dynamic = ProductionTarget(
        target_identity="smartrecruiters:servicenow",
        source="smartrecruiters",
        coordinates={"board": "servicenow"},
        company_hint="servicenow",
        health_current_postings=707,
        health_inventory_exact=True,
    )
    duplicate = base.targets[0].model_copy()

    runtime, evidence = overlay_admitted_targets(base, [dynamic, duplicate])

    assert runtime.registry_id.startswith("base-live-")
    assert len(runtime.targets) == 2
    assert runtime.target_counts_by_source == {
        "greenhouse": 1,
        "smartrecruiters": 1,
    }
    assert evidence["dynamic_admitted_targets"] == 1
    assert len(evidence["dynamic_admission_sha256"]) == 64
    assert evidence["runtime_registry_sha256"]


def test_common_crawl_discovery_advances_persisted_page_cursor(tmp_path: Path) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": (
                            "https://index.commoncrawl.org/"
                            "CC-MAIN-2026-39-index"
                        ),
                    }
                ],
                request=request,
            )
        params = request.url.params
        if params.get("showNumPages") == "true":
            return httpx.Response(
                200,
                json={"blocks": 2, "pages": 2, "pageSize": 1},
                request=request,
            )
        page = int(params.get("page", "0"))
        posting_id = "744000148862459" if page == 0 else "744000148862460"
        body = json.dumps(
            {
                "url": (
                    "https://jobs.smartrecruiters.com/ServiceNow/"
                    f"{posting_id}-software-engineer"
                ),
                "timestamp": "20261003120000",
                "status": "200",
                "mime": "text/html",
            }
        )
        return httpx.Response(200, text=body + "\n", request=request)

    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    store = SourceDiscoveryStore(repository)
    query = DiscoveryQuery("smartrecruiters", "jobs.smartrecruiters.com/*")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        discovery = CommonCrawlDiscovery(
            client,
            store,
            delay_seconds=0,
            queries=(query,),
        )
        first = discovery.discover(
            base_target_identities=set(),
            observed_at=NOW,
        )
        second = discovery.discover(
            base_target_identities=set(),
            observed_at=NOW + timedelta(hours=1),
        )

    assert first["new_targets"] == 1
    assert second["new_targets"] == 0
    cursor = store.get_cursor(
        discovery_source="commoncrawl-cdx",
        query_id="smartrecruiters",
    )
    assert cursor is not None
    assert cursor["page"] == CommonCrawlDiscovery._initial_page(
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        pages=2,
    )
    assert cursor["pages"] == 2
    # Page count is fetched only for the first encounter with this crawl.
    assert sum("showNumPages=true" in value for value in requests) == 1
    assert any("page=0" in value for value in requests)
    assert any("page=1" in value for value in requests)


def test_common_crawl_retries_transient_index_failure(tmp_path: Path) -> None:
    page_count_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal page_count_attempts
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": (
                            "https://index.commoncrawl.org/"
                            "CC-MAIN-2026-39-index"
                        ),
                    }
                ],
                request=request,
            )
        if request.url.params.get("showNumPages") == "true":
            page_count_attempts += 1
            if page_count_attempts == 1:
                return httpx.Response(504, request=request)
            return httpx.Response(
                200,
                json={"blocks": 1, "pages": 1, "pageSize": 1},
                request=request,
            )
        return httpx.Response(
            200,
            text=json.dumps(
                {
                    "url": (
                        "https://jobs.smartrecruiters.com/ServiceNow/"
                        "744000148862459-software-engineer"
                    ),
                    "timestamp": "20261003120000",
                    "status": "200",
                    "mime": "text/html",
                }
            )
            + "\n",
            request=request,
        )

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    query = DiscoveryQuery("smartrecruiters", "jobs.smartrecruiters.com/*")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(
            client,
            store,
            delay_seconds=0,
            retries=2,
            queries=(query,),
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert page_count_attempts == 2
    assert report["queries_succeeded"] == 1
    assert report["new_targets"] == 1



def test_common_crawl_opens_circuit_after_consecutive_index_outages(
    tmp_path: Path,
) -> None:
    page_count_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal page_count_attempts
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": (
                            "https://index.commoncrawl.org/"
                            "CC-MAIN-2026-39-index"
                        ),
                    }
                ],
                request=request,
            )
        if request.url.params.get("showNumPages") == "true":
            page_count_attempts += 1
            return httpx.Response(503, request=request)
        raise AssertionError("A page request should not follow failed page counts")

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    queries = (
        DiscoveryQuery("greenhouse", "boards.greenhouse.io/*"),
        DiscoveryQuery("ashby", "jobs.ashbyhq.com/*"),
        DiscoveryQuery("lever", "jobs.lever.co/*"),
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(
            client,
            store,
            delay_seconds=0,
            retries=2,
            queries=queries,
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert page_count_attempts == 6
    assert report["queries_failed"] == 2
    assert report["queries_skipped"] == 1
    assert [item["status"] for item in report["queries"]] == [
        "failed",
        "failed",
        "skipped",
    ]
    assert report["queries"][2]["reason"] == "index_unavailable_circuit_breaker"
    assert store.get_cursor(
        discovery_source="commoncrawl-cdx",
        query_id="lever",
    ) is None


@pytest.mark.parametrize("spacing", [timedelta(hours=8), timedelta(days=1)])
def test_common_crawl_rotates_query_priority_across_outage_runs(tmp_path, spacing):
    attempts = []

    def handler(request: httpx.Request):
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{
                "id": "CC-MAIN-fixture",
                "cdx-api": "https://index.commoncrawl.org/fixture-index",
            }])
        assert request.url.params.get("showNumPages") == "true"
        attempts.append(request.url.params["url"])
        return httpx.Response(503)

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "rotation.sqlite3"))
    patterns = set()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        discovery = CommonCrawlDiscovery(client, store, delay_seconds=0,
                                         rotate_query_order=True)
        for n in range(len(DISCOVERY_QUERIES)):
            attempts.clear()
            observed = NOW + n * spacing
            report = discovery.discover(base_target_identities=set(), observed_at=observed)
            assert len(attempts) == 6
            assert report["queries_failed"] == 2
            assert report["queries_skipped"] == len(DISCOVERY_QUERIES) - 2
            patterns.update(attempts)
            assert all(store.get_cursor(discovery_source="commoncrawl-cdx", query_id=q.query_id)
                       is None for q in DISCOVERY_QUERIES)
        previous = attempts.copy()
        attempts.clear()
        discovery.discover(base_target_identities=set(), observed_at=observed + timedelta(minutes=5))
        assert attempts == previous
    assert patterns == {q.pattern for q in DISCOVERY_QUERIES}


def test_common_crawl_query_rotation_preserves_successful_page_cursors(tmp_path):
    page_requests = []

    def handler(request: httpx.Request):
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{
                "id": "CC-MAIN-fixture",
                "cdx-api": "https://index.commoncrawl.org/fixture-index",
            }])
        if request.url.params.get("showNumPages") == "true":
            return httpx.Response(200, json={"pages": 3})
        page_requests.append((request.url.params["url"], int(request.url.params["page"])))
        return httpx.Response(200, text="")

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "rotation-success.sqlite3"))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        discovery = CommonCrawlDiscovery(client, store, delay_seconds=0, rotate_query_order=True)
        assert discovery.discover(base_target_identities=set(), observed_at=NOW)["queries_succeeded"] == len(DISCOVERY_QUERIES)
        first_pages = dict(page_requests)
        page_requests.clear()
        assert discovery.discover(base_target_identities=set(), observed_at=NOW+timedelta(hours=8))["queries_succeeded"] == len(DISCOVERY_QUERIES)
    assert set(dict(page_requests)) == set(first_pages)
    for query in DISCOVERY_QUERIES:
        stride = CommonCrawlDiscovery._page_stride(query_id=query.query_id, pages=3)
        assert dict(page_requests)[query.pattern] == (first_pages[query.pattern] + stride) % 3


def test_common_crawl_404_page_count_still_fails_closed(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": (
                            "https://index.commoncrawl.org/"
                            "CC-MAIN-2026-39-index"
                        ),
                    }
                ],
                request=request,
            )
        return httpx.Response(404, request=request)

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    query = DiscoveryQuery("lever-global", "jobs.lever.co/*")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(
            client,
            store,
            delay_seconds=0,
            queries=(query,),
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert report["queries_failed"] == 1
    assert report.get("queries_succeeded", 0) == 0
    assert store.get_cursor(
        discovery_source="commoncrawl-cdx",
        query_id="lever-global",
    ) is None


def test_common_crawl_404_page_advances_cursor_as_empty_page(
    tmp_path: Path,
) -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "CC-MAIN-2026-39",
                        "cdx-api": (
                            "https://index.commoncrawl.org/"
                            "CC-MAIN-2026-39-index"
                        ),
                    }
                ],
                request=request,
            )
        if request.url.params.get("showNumPages") == "true":
            return httpx.Response(
                200,
                json={"blocks": 2, "pages": 2, "pageSize": 1},
                request=request,
            )
        requested_pages.append(int(request.url.params.get("page", "0")))
        return httpx.Response(404, request=request)

    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    query = DiscoveryQuery("lever-global", "jobs.lever.co/*")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(
            client,
            store,
            delay_seconds=0,
            queries=(query,),
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert report["queries_succeeded"] == 1
    assert report.get("queries_failed", 0) == 0
    assert report.get("index_records", 0) == 0
    cursor = store.get_cursor(
        discovery_source="commoncrawl-cdx",
        query_id="lever-global",
    )
    assert cursor is not None
    assert requested_pages == [
        CommonCrawlDiscovery._initial_page(
            crawl_id="CC-MAIN-2026-39",
            query_id="lever-global",
            pages=2,
        )
    ]
    assert cursor["page"] != requested_pages[0]


def test_provider_health_probe_is_authoritative_for_smartrecruiters() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.smartrecruiters.com"
        return httpx.Response(
            200,
            json={
                "offset": 0,
                "limit": 1,
                "totalFound": 23,
                "content": [{"id": "posting"}],
            },
            request=request,
        )

    target = {
        "target_identity": "smartrecruiters:servicenow",
        "source": "smartrecruiters",
        "coordinates": {"board": "servicenow"},
        "company_hint": "servicenow",
    }
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = SourceAdmissionProbe(
            client,
            delay_seconds=0,
            retries=0,
        ).probe(target)

    assert result == {
        "classification": "active",
        "request_count": 1,
        "http_status": 200,
        "current_postings": 23,
        "inventory_exact": True,
        "error": None,
    }


def test_provider_health_probe_never_treats_404_as_empty_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="missing", request=request)

    target = {
        "target_identity": "ashby:missing",
        "source": "ashby",
        "coordinates": {"board": "missing"},
        "company_hint": "missing",
    }
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = SourceAdmissionProbe(
            client,
            delay_seconds=0,
            retries=0,
        ).probe(target)

    assert result["classification"] == "invalid"
    assert result["current_postings"] is None


def test_due_admitted_health_recheck_precedes_unchecked_candidate(
    tmp_path: Path,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    active = candidate_from_url(
        "https://jobs.smartrecruiters.com/ServiceNow/"
        "744000148862459-software-engineer"
    )
    unchecked = candidate_from_url(
        "https://jobs.smartrecruiters.com/Visa/"
        "744000112644773-senior-software-engineer"
    )
    assert active is not None
    assert unchecked is not None

    store.observe_candidate(
        **active,
        discovery_source="commoncrawl-cdx",
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        captured_at="20261003120000",
        discovered_url=(
            "https://jobs.smartrecruiters.com/ServiceNow/"
            "744000148862459-software-engineer"
        ),
        observed_at=NOW,
    )
    store.observe_candidate(
        **unchecked,
        discovery_source="commoncrawl-cdx",
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        captured_at="20261003120100",
        discovered_url=(
            "https://jobs.smartrecruiters.com/Visa/"
            "744000112644773-senior-software-engineer"
        ),
        observed_at=NOW,
    )
    store.record_health(
        target_identity=active["target_identity"],
        checked_at=NOW,
        result={
            "classification": "active",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 10,
            "inventory_exact": True,
            "error": None,
        },
    )

    due = store.health_candidates(
        now=NOW + timedelta(hours=24),
        limit=1,
    )

    assert [value["target_identity"] for value in due] == [
        active["target_identity"]
    ]


def test_retryable_previously_admitted_target_precedes_unchecked_backlog(
    tmp_path: Path,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    retryable = candidate_from_url(
        "https://jobs.smartrecruiters.com/ServiceNow/"
        "744000148862459-software-engineer"
    )
    unchecked = candidate_from_url(
        "https://jobs.smartrecruiters.com/Visa/"
        "744000112644773-senior-software-engineer"
    )
    assert retryable is not None
    assert unchecked is not None

    for candidate, captured, discovered_url in (
        (
            retryable,
            "20261003120000",
            "https://jobs.smartrecruiters.com/ServiceNow/744000148862459-software-engineer",
        ),
        (
            unchecked,
            "20261003120100",
            "https://jobs.smartrecruiters.com/Visa/744000112644773-senior-software-engineer",
        ),
    ):
        store.observe_candidate(
            **candidate,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at=captured,
            discovered_url=discovered_url,
            observed_at=NOW,
        )

    store.record_health(
        target_identity=retryable["target_identity"],
        checked_at=NOW,
        result={
            "classification": "active",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 10,
            "inventory_exact": True,
            "error": None,
        },
    )
    store.record_health(
        target_identity=retryable["target_identity"],
        checked_at=NOW + timedelta(hours=24),
        result={
            "classification": "rate_limited",
            "request_count": 3,
            "http_status": 429,
            "current_postings": None,
            "inventory_exact": None,
            "error": "HTTP 429",
        },
    )

    due = store.health_candidates(
        now=NOW + timedelta(hours=30),
        limit=1,
    )

    assert [value["target_identity"] for value in due] == [
        retryable["target_identity"]
    ]



def test_health_candidates_reserve_capacity_for_unchecked_backlog(
    tmp_path: Path,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))

    for index in range(4):
        url = (
            "https://jobs.smartrecruiters.com/"
            f"Active{index}/74400020000000{index}-software-engineer"
        )
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at=f"2026100311{index:02d}00",
            discovered_url=url,
            observed_at=NOW,
        )
        store.record_health(
            target_identity=candidate["target_identity"],
            checked_at=NOW,
            result={
                "classification": "active",
                "request_count": 1,
                "http_status": 200,
                "current_postings": 10,
                "inventory_exact": True,
                "error": None,
            },
        )

    for index in range(4):
        url = (
            "https://jobs.smartrecruiters.com/"
            f"Unchecked{index}/74400030000000{index}-software-engineer"
        )
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at=f"2026100312{index:02d}00",
            discovered_url=url,
            observed_at=NOW,
        )

    selected = store.health_candidates(
        now=NOW + timedelta(hours=24),
        limit=4,
    )

    reasons = [candidate["health_selection_reason"] for candidate in selected]
    assert reasons.count("new_candidate") == 2
    assert reasons.count("routine") == 2
    assert sum(candidate["ever_admitted"] for candidate in selected) == 2

    summary = store.summary(now=NOW + timedelta(hours=24))
    assert summary["health_unchecked_targets"] == 4
    assert summary["health_due_unchecked_targets"] == 4
    assert summary["health_due_previously_admitted_targets"] == 4



def test_health_candidates_preserve_one_hour_admission_window(
    tmp_path: Path,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))
    url = (
        "https://jobs.smartrecruiters.com/"
        "ShortWindow/744000600000001-software-engineer"
    )
    candidate = candidate_from_url(url)
    assert candidate is not None
    store.observe_candidate(
        **candidate,
        discovery_source="commoncrawl-cdx",
        crawl_id="CC-MAIN-2026-39",
        query_id="smartrecruiters",
        captured_at="20261003150000",
        discovered_url=url,
        observed_at=NOW,
    )

    selected = store.health_candidates(
        now=NOW,
        limit=1,
        admission_max_age_hours=1,
    )

    assert [value["target_identity"] for value in selected] == [
        candidate["target_identity"]
    ]
    assert selected[0]["health_selection_reason"] == "new_candidate"


@pytest.mark.parametrize(
    "limit,expected_new,unchecked_count", [(1, 0, 1), (2, 0, 1), (3, 1, 1), (3, 0, 0)],
)
def test_expiry_guard_bounded_first_probe_share(
    tmp_path: Path, limit: int, expected_new: int, unchecked_count: int,
) -> None:
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "jobs.sqlite3"))

    for index in range(3):
        url = (
            "https://jobs.smartrecruiters.com/"
            f"Guarded{index}/74400040000000{index}-software-engineer"
        )
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at=f"2026100313{index:02d}00",
            discovered_url=url,
            observed_at=NOW,
        )
        store.record_health(
            target_identity=candidate["target_identity"],
            checked_at=NOW,
            result={
                "classification": "active",
                "request_count": 1,
                "http_status": 200,
                "current_postings": 10,
                "inventory_exact": True,
                "error": None,
            },
        )

    for index in range(unchecked_count):
        unchecked_url = (
            "https://jobs.smartrecruiters.com/"
            f"UncheckedGuard{index}/744000500000001-software-engineer"
        )
        unchecked = candidate_from_url(unchecked_url)
        assert unchecked is not None
        store.observe_candidate(
            **unchecked,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at="20261003140000",
            discovered_url=unchecked_url,
            observed_at=NOW,
        )

    selected = store.health_candidates(
        now=NOW + timedelta(hours=43),
        limit=limit,
        admission_max_age_hours=48,
        expiry_guard_hours=6,
        rotate_saturated_ordinary=True,
    )

    assert len(selected) == limit
    assert sum(row["health_selection_reason"] == "new_candidate" for row in selected) == expected_new
    assert sum(row["health_selection_reason"] == "expiry_guard" for row in selected) == limit - expected_new
    assert len({row["target_identity"] for row in selected}) == limit
    assert len(store.admitted_targets(now=NOW + timedelta(hours=43))) == 3
    assert not store.admitted_targets(now=NOW + timedelta(hours=49))


@pytest.mark.parametrize("runtime_budget", [None, 1200])
def test_run_once_persists_completed_health_chunks_before_later_failure(
    tmp_path: Path,
    monkeypatch, runtime_budget,
) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    for index in range(11):
        url = (
            "https://jobs.smartrecruiters.com/"
            f"Board{index}/74400010000000{index}-software-engineer"
        )
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate,
            discovery_source="commoncrawl-cdx",
            crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters",
            captured_at=f"2026100312{index:02d}00",
            discovered_url=url,
            observed_at=NOW,
        )

    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps(_base_registry().model_dump(mode="json")),
        encoding="utf-8",
    )

    calls = 0

    def probe(_self, _candidate):
        nonlocal calls
        calls += 1
        if calls == 11:
            raise RuntimeError("simulated late health failure")
        return {
            "classification": "active",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 1,
            "inventory_exact": True,
            "error": None,
        }

    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)

    try:
        run_once(
            database=database,
            base_registry_path=registry_path,
            output=tmp_path / "report.json",
            max_health_checks=11,
            discovery_delay_seconds=0,
            health_delay_seconds=0,
            skip_discovery=True,
            now=NOW,
            ordinary_runtime_budget_seconds=runtime_budget,
        )
    except RuntimeError as exc:
        assert str(exc) == "simulated late health failure"
    else:
        raise AssertionError("expected the simulated late health failure")

    summary = SourceDiscoveryStore(SQLiteRepository(database)).summary(now=NOW)
    assert summary["health_evidence_rows"] == 10
    assert not (tmp_path / "report.json").exists()
    if runtime_budget is not None:
        progress = json.loads((tmp_path / "report.progress.json").read_text())
        assert progress["stage"] == "health"
        assert progress["committed"] == 10
        assert progress["newly_admitted"] == 10



@pytest.mark.parametrize("budget,age", [(301, 48), (300, 49), (0, 48), (300, 0)])
def test_ordinary_discovery_invalid_bounds_hold_before_database_or_network(tmp_path, monkeypatch, budget, age):
    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid discovery bounds reached database or network")

    monkeypatch.setattr("job_scout.source_discovery.create_repository", forbidden)
    monkeypatch.setattr("job_scout.source_discovery.httpx.Client", forbidden)
    with pytest.raises(ValueError, match="health budget or evidence age"):
        run_once(database=tmp_path / "unopened.sqlite", base_registry_path=tmp_path / "unopened.json",
                 output=tmp_path / "unwritten.json", max_health_checks=budget,
                 admission_max_age_hours=age, now=NOW)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command,extra", [
    ("run", ["--max-health-checks", "301"]),
    ("run", ["--admission-max-age-hours", "49"]),
    ("status", ["--admission-max-age-hours", "49"]),
    ("status", ["--admission-max-age-hours", "0"]),
])
def test_cli_invalid_admission_bounds_fail_before_read_or_run(tmp_path, monkeypatch, capsys, command, extra):
    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid CLI bounds reached database or runtime")

    monkeypatch.setattr("job_scout.source_discovery.create_repository", forbidden)
    monkeypatch.setattr("job_scout.source_discovery.run_once", forbidden)
    args = ["source-discovery", command, "--database", str(tmp_path / "unopened.sqlite"),
            "--base-registry", str(tmp_path / "unopened.json"), *extra]
    if command == "run":
        args += ["--output", str(tmp_path / "unwritten.json")]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 2
    assert "must be between" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_admission_store_cannot_extend_runtime_health_age_or_candidate_limit(tmp_path):
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "synthetic.sqlite"))
    url = "https://job-boards.greenhouse.io/synthetic/jobs/1234"
    candidate = candidate_from_url(url)
    assert candidate is not None
    checked = NOW - timedelta(hours=48)
    store.observe_candidate(**candidate, discovery_source="synthetic-only", crawl_id="fixture",
                            query_id="fixture", captured_at="20261001000000", discovered_url=url,
                            observed_at=checked)
    store.record_health(target_identity=candidate["target_identity"], checked_at=checked,
                        result={"classification": "active", "request_count": 1, "http_status": 200,
                                "current_postings": 1, "inventory_exact": True})
    assert len(store.admitted_snapshot(now=NOW, max_health_age_hours=48)[0]) == 1
    next_hour = NOW + timedelta(hours=1)
    assert store.admitted_targets(now=next_hour) == []
    # The same frozen row would be falsely presented as currently bound with a
    # caller-chosen 49h runtime window. It is not a history query.
    with pytest.raises(ValueError, match="health age"):
        store.admitted_snapshot(now=next_hour, max_health_age_hours=49)
    with pytest.raises(ValueError, match="health age"):
        store.health_candidates(now=NOW, limit=300, admission_max_age_hours=49)
    with pytest.raises(ValueError, match="candidate limit"):
        store.health_candidates(now=NOW, limit=301)
    assert store.health_candidates(now=NOW, limit=300, admission_max_age_hours=48)


def exercise_monotonic_health(store):
    active = {
        "classification": "active", "current_postings": 1, "inventory_exact": True,
        "http_status": 200, "request_count": 1, "error": None,
    }
    invalid = {
        "classification": "invalid", "current_postings": None, "inventory_exact": None,
        "http_status": 404, "request_count": 1, "error": "HTTP 404",
    }
    latest = NOW + timedelta(hours=2)
    earlier = latest - timedelta(hours=1)

    def observe(board):
        url = f"https://job-boards.greenhouse.io/{board}/jobs/123"
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate, discovery_source="commoncrawl-cdx", crawl_id="synthetic-health",
            query_id="greenhouse", captured_at=NOW.isoformat(),
            discovered_url=url, observed_at=NOW,
        )
        return candidate["target_identity"]

    def record(identity, checked, result):
        return store.record_health_batch([(identity, checked, result)])

    def state(identity):
        with store.repository.connect() as connection:
            return dict(connection.execute(
                "SELECT latest_health_classification,latest_health_checked_at,"
                "latest_health_evidence_sha256,admitted,admitted_at,next_health_check_at "
                "FROM source_discovery_targets WHERE target_identity=?", (identity,),
            ).fetchone())

    first = observe("monotonic-active")
    assert record(first, latest, active) == [(first, "newly_admitted")]
    before = state(first)
    assert record(first, earlier, invalid) == []
    assert state(first) == before
    assert first in {target.target_identity for target in store.admitted_targets(now=latest)}

    second = observe("monotonic-invalid")
    assert record(second, latest, invalid) == []
    before = state(second)
    assert record(second, earlier, active) == []
    assert state(second) == before
    assert second not in {target.target_identity for target in store.admitted_targets(now=latest)}

    # Equal-time distinct observations hold, regardless of arrival order;
    # exact duplicate replay is idempotent and cannot clear the hold.
    for board, initial, conflicting in (
        ("monotonic-tie-a", active, invalid), ("monotonic-tie-b", invalid, active),
    ):
        identity = observe(board)
        assert record(identity, latest, initial) == (
            [(identity, "newly_admitted")] if initial == active else []
        )
        exact = state(identity)
        assert record(identity, latest, initial) == []
        assert state(identity) == exact
        assert record(identity, latest, conflicting) == []
        held = state(identity)
        assert held["latest_health_classification"] == "transient_failure"
        assert held["admitted"] == 0
        assert held["next_health_check_at"] == (latest + timedelta(hours=6)).isoformat()
        record(identity, latest, initial)
        record(identity, earlier, active)
        assert state(identity) == held
        assert identity not in {target.target_identity for target in store.admitted_targets(now=latest)}
        with store.repository.connect() as connection:
            rows = connection.execute(
                "SELECT classification,request_count,evidence_sha256 "
                "FROM source_discovery_health_evidence WHERE target_identity=?",
                (identity,),
            ).fetchall()
        assert len(rows) == 4
        markers = [row for row in rows if row["evidence_sha256"] == held["latest_health_evidence_sha256"]]
        assert len(markers) == 1
        assert markers[0]["request_count"] == 0
        # Retention cannot delete the current witness even if tied hashes sort
        # after it. A newer valid observation may later clear the local hold.
        store.prune_evidence(now=latest + timedelta(days=31), retention_days=30)
        with store.repository.connect() as connection:
            marker = connection.execute(
                "SELECT request_count FROM source_discovery_health_evidence WHERE evidence_sha256=?",
                (held["latest_health_evidence_sha256"],),
            ).fetchone()
        assert marker is not None and marker["request_count"] == 0
        assert record(identity, latest + timedelta(hours=7), active) == [
            (identity, "reactivated" if initial == active else "newly_admitted"),
        ]
        assert identity in {
            target.target_identity for target in store.admitted_targets(now=latest + timedelta(hours=7))
        }

    # A temporary active intermediate state in the same transaction has
    # never become an externally visible admission transition.
    transient = observe("monotonic-batch-transient")
    assert store.record_health_batch([
        (transient, latest, active), (transient, latest, invalid),
    ]) == []
    assert state(transient)["admitted"] == 0
    assert state(transient)["admitted_at"] is None
    recovered_at = latest + timedelta(hours=7)
    assert record(transient, recovered_at, active) == [(transient, "newly_admitted")]
    assert state(transient)["admitted_at"] == recovered_at.isoformat()
    # Committed historical admission must not disappear when a later batch
    # ends held after an intermediate observation.
    historically_admitted = observe("monotonic-batch-historical")
    assert record(historically_admitted, NOW, active) == [(historically_admitted, "newly_admitted")]
    assert store.record_health_batch([
        (historically_admitted, latest, active), (historically_admitted, latest, invalid),
    ]) == []
    assert state(historically_admitted)["admitted_at"] == NOW.isoformat()
    assert state(historically_admitted)["admitted"] == 0
    assert record(historically_admitted, recovered_at, active) == [(historically_admitted, "reactivated")]
    assert state(historically_admitted)["admitted_at"] == NOW.isoformat()
    # The actual indexed and board runtime inputs consume the same admission
    # state; verify the recovered exact employer lead through normal inventory.
    from test_headcountlabs_verify import US_BRIEF, _hcl_record

    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.headcountlabs_verify import persist_admitted_verified_leads

    verification_now = latest + timedelta(hours=7)
    admitted = store.admitted_targets(now=verification_now)
    approved = {target.target_identity: target.company_hint for target in admitted}
    runtime, _ = overlay_admitted_targets(_base_registry(), admitted)
    assert first in {target.target_identity for target in runtime.targets}
    assert second not in {target.target_identity for target in runtime.targets}
    urls = [
        "https://job-boards.greenhouse.io/monotonic-active/jobs/123",
        "https://job-boards.greenhouse.io/monotonic-invalid/jobs/123",
    ]
    leads = []
    for index, url in enumerate(urls):
        record = _hcl_record(
            f"monotonic-{index}", url, "greenhouse", source_posted_at=NOW.isoformat(),
        )
        record["postings"][0].update(
            first_seen_at=NOW.isoformat(), last_completed_fetch_at=latest.isoformat(),
            latest_application_check={"result": "available", "checked_at": latest.isoformat()},
        )
        leads.append(extract_headcountlabs_lead(
            record, region="us", allowed_countries={"US"}, brief=US_BRIEF,
        ))
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.url.path == "/v1/boards/monotonic-active/jobs/123"
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": urls[0],
            "location": {"name": "Remote, United States"},
            "content": "<p>Remote US software engineer role.</p>",
            "first_published": NOW.isoformat(),
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = persist_admitted_verified_leads(
            leads, repository=store.repository, brief=US_BRIEF, now=verification_now,
            client=client, approved_companies=approved,
        )
    assert calls == ["/v1/boards/monotonic-active/jobs/123"]
    assert report["persisted_jobs"] == 1
    assert report["deferred_unadmitted"] == 1


def test_health_admission_observations_are_monotonic(tmp_path):
    exercise_monotonic_health(SourceDiscoveryStore(SQLiteRepository(tmp_path / "monotonic.sqlite3")))


def test_run_report_counts_only_actual_committed_admission_transitions(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from job_scout import source_discovery

    database = tmp_path / "transitions.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    active = {
        "classification": "active", "current_postings": 1, "inventory_exact": True,
        "http_status": 200, "request_count": 1, "error": None,
    }
    invalid = {
        "classification": "invalid", "current_postings": None, "inventory_exact": None,
        "http_status": 404, "request_count": 1, "error": "HTTP 404",
    }
    identities = {}
    for name in ("new", "reactivated", "stale", "duplicate"):
        url = f"https://job-boards.greenhouse.io/synthetic-{name}/jobs/123"
        candidate = candidate_from_url(url)
        assert candidate is not None
        identity = candidate["target_identity"]
        identities[name] = identity
        store.observe_candidate(
            **candidate, discovery_source="commoncrawl-cdx", crawl_id="synthetic",
            query_id="greenhouse", captured_at=NOW.isoformat(), discovered_url=url,
            observed_at=NOW - timedelta(days=10),
        )
        if name == "reactivated":
            store.record_health(target_identity=identity, checked_at=NOW - timedelta(days=9), result=active)
            store.record_health(target_identity=identity, checked_at=NOW - timedelta(days=8), result=invalid)

    # Simulate a reviewed selection without introducing any real employer or
    # changing the ordinary review authority implementation.
    monkeypatch.setattr(source_discovery, "REVIEWED_GREENHOUSE_SEEDS", [
        SimpleNamespace(identity=identity) for identity in identities.values()
    ])
    monkeypatch.setattr(source_discovery, "_queue_reviewed_greenhouse", lambda *args, **kwargs: {})

    def probe(_self, candidate, **_kwargs):
        identity = candidate["target_identity"]
        if identity == identities["stale"]:
            # This older in-progress observation completes after a newer
            # independent result has already become authoritative.
            store.record_health(
                target_identity=identity, checked_at=NOW + timedelta(minutes=1), result=invalid,
            )
        elif identity == identities["duplicate"]:
            # Another caller committed exactly this observation first.
            store.record_health(target_identity=identity, checked_at=NOW, result=active)
        return active

    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)
    registry = tmp_path / "registry.json"
    registry.write_text(_base_registry().model_dump_json(), encoding="utf-8")
    report = run_once(
        database=database, base_registry_path=registry, output=tmp_path / "report.json",
        max_health_checks=4, now=NOW, skip_discovery=True, include_reviewed_greenhouse_v1=True,
    )
    assert report["health"]["checked"] == 4
    assert report["health"]["classifications"] == {"active": 4}
    assert report["health"]["newly_admitted"] == 1
    assert report["health"]["reactivated"] == 1
    assert report["reviewed_seed"]["newly_admitted_identities"] == [identities["new"]]
    assert set(report["reviewed_seed"]["active_in_final_overlay"]) == {
        identities["new"], identities["reactivated"], identities["duplicate"],
    }
    assert report["runtime_overlay"]["dynamic_admitted_targets"] == 3


@pytest.mark.parametrize(
    "reviewed,skip,injected,expected",
    [(False, False, False, ["ordinary"]), (True, False, False, ["strict"]),
     (False, True, False, []), (False, False, True, ["injected"])],
)
def test_ordinary_discovery_only_rotates_builtin_query_order(
    tmp_path, monkeypatch, reviewed, skip, injected, expected,
):
    from types import SimpleNamespace

    from job_scout import source_discovery

    seen = []

    class Builtin:
        def __init__(self, client, store, *, delay_seconds, **kwargs):
            if kwargs:
                assert kwargs == {"rotate_query_order": True}
                seen.append("ordinary")
            else:
                seen.append("strict")

        def discover(self, **kwargs):
            return {"queries_failed": 0, "queries": []}

    def injected_factory(client, store, *, delay_seconds):
        seen.append("injected")
        return SimpleNamespace(discover=lambda **_: {"queries_failed": 0, "queries": []})

    monkeypatch.setattr(source_discovery, "CommonCrawlDiscovery", Builtin)
    monkeypatch.setattr(source_discovery, "_queue_reviewed_greenhouse", lambda *a, **kw: {})
    monkeypatch.setattr(SourceAdmissionProbe, "probe", lambda *a, **kw: pytest.fail("no live health requests"))
    registry = tmp_path / "registry.json"
    registry.write_text(_base_registry().model_dump_json(), encoding="utf-8")
    run_once(database=tmp_path / "db.sqlite", base_registry_path=registry,
             output=tmp_path / "report.json", max_health_checks=1, now=NOW,
             enable_headcountlabs=False, include_reviewed_greenhouse_v1=reviewed,
             skip_discovery=skip, discovery_factory=injected_factory if injected else None)
    assert seen == expected


@pytest.mark.parametrize("budget,expected", [(12, 3), (60, 11)])
def test_ordinary_runtime_budget_commits_completed_probes_and_leaves_tail_due(tmp_path, monkeypatch, budget, expected):
    database = tmp_path / "jobs.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    for index in range(11):
        url = f"https://jobs.smartrecruiters.com/Board{index}/74400010000000{index}-software-engineer"
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate, discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters", captured_at=f"2026100312{index:02d}00",
            discovered_url=url, observed_at=NOW,
        )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps(_base_registry().model_dump(mode="json")))
    clock = 0
    calls = []

    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: clock)

    def probe(_self, candidate):
        nonlocal clock
        clock += 5
        calls.append(candidate["target_identity"])
        return {"classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True, "error": None}

    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)
    report = run_once(database=database, base_registry_path=registry_path, output=tmp_path / "report.json",
                      max_health_checks=11, skip_discovery=True, enable_headcountlabs=False, now=NOW,
                      ordinary_runtime_budget_seconds=budget)
    assert len(calls) == expected
    assert report["health"]["checked"] == expected
    assert report["health"]["selected"] == 11
    assert report["health"]["deferred_due_to_runtime"] == 11 - expected
    assert report["health"]["newly_admitted"] == expected
    assert store.summary(now=NOW)["health_evidence_rows"] == expected
    due = store.health_candidates(now=NOW, limit=11, admission_max_age_hours=48)
    assert len(due) == 11 - expected
    assert not set(calls).intersection(row["target_identity"] for row in due)
    assert json.loads((tmp_path / "report.progress.json").read_text()) == {
        "stage": "complete", "elapsed_seconds": expected * 5, "selected": 11, "committed": expected,
        "deferred_due_to_runtime": 11 - expected,
    }
    assert json.loads((tmp_path / "report.json").read_text()) == report


@pytest.mark.parametrize("budget,extra", [(0, {}), (1201, {}), (True, {}), (60, {"include_reviewed_greenhouse_v1": True})])
def test_ordinary_runtime_budget_does_not_apply_to_scoped_or_invalid_runs(tmp_path, monkeypatch, budget, extra):
    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid ordinary runtime budget reached database")

    monkeypatch.setattr("job_scout.source_discovery.create_repository", forbidden)
    with pytest.raises(ValueError, match="runtime budget is only for ordinary discovery"):
        run_once(database=tmp_path / "db.sqlite", base_registry_path=tmp_path / "registry.json",
                 output=tmp_path / "report.json", ordinary_runtime_budget_seconds=budget, **extra)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status,jobs,expected", [
    (200, [], "valid_empty"),
    (200, [{"shortcode": "BAD", "title": "Software Engineer"}], "malformed_response"),
    (200, [{"shortcode": "WORKABLE001", "title": "Software Engineer"}] * 2, "malformed_response"),
    (429, [], "rate_limited"),
    (403, [], "restricted"),
])
def test_workable_health_stays_exact_and_never_retries(status, jobs, expected):
    calls = []
    def handler(request):
        calls.append(request.url)
        return httpx.Response(status, json={"jobs": jobs})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe = SourceAdmissionProbe(client, delay_seconds=0, retries=2)
        result = probe.probe({"target_identity": "workable:flosum", "source": "workable",
                              "coordinates": {"board": "flosum"}, "company_hint": "Flosum"})
        assert result["classification"] == expected
        assert len(calls) == 1
        with pytest.raises(ValueError, match="exact approved board"):
            probe.probe({"target_identity": "workable:other", "source": "workable",
                         "coordinates": {"board": "other"}, "company_hint": "Other"})
        assert len(calls) == 1


def test_existing_workable_candidate_only_health_checked_by_ordinary_run(tmp_path, monkeypatch):
    database = tmp_path / "jobs.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    store.observe_candidate(
        target_identity="workable:flosum", source="workable", coordinates={"board": "flosum"},
        company_hint="Flosum", discovery_source="headcountlabs", crawl_id="fixture",
        query_id="fixture", captured_at="20261003120000", observed_at=NOW,
        discovered_url="https://apply.workable.com/flosum/j/WORKABLE001",
    )
    registry = tmp_path / "registry.json"
    registry.write_text(_base_registry().model_dump_json(), encoding="utf-8")
    calls = []

    def probe(_self, candidate):
        calls.append(candidate["target_identity"])
        return {"classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True, "error": None}

    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)
    common = {"database": database, "base_registry_path": registry, "max_health_checks": 5,
              "skip_discovery": True, "enable_headcountlabs": False, "now": NOW}
    scoped = run_once(output=tmp_path / "scoped.json", **common)
    assert scoped["health"]["checked"] == 0 and not calls
    ordinary = run_once(output=tmp_path / "ordinary.json", ordinary_runtime_budget_seconds=60, **common)
    assert calls == ["workable:flosum"]
    assert ordinary["health"]["newly_admitted"] == 1
    assert store.admitted_targets(now=NOW)[0].target_identity == "workable:flosum"


def test_ordinary_runtime_limited_saturated_health_queue_reaches_new_boards(tmp_path, monkeypatch):
    database = tmp_path / "jobs.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    old = NOW - timedelta(hours=43)
    new_ids = set()
    for index in range(255):
        url = f"https://jobs.smartrecruiters.com/Board{index:03d}/744000100000001-software-engineer"
        candidate = candidate_from_url(url)
        assert candidate is not None
        existing = index < 240
        store.observe_candidate(
            **candidate, discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-2026-39",
            query_id="smartrecruiters", captured_at="20261003120000",
            discovered_url=url, observed_at=old if existing else NOW,
        )
        if existing:
            store.record_health(
                target_identity=candidate["target_identity"], checked_at=old,
                result={"classification": "active", "request_count": 1, "http_status": 200,
                        "current_postings": 1, "inventory_exact": True, "error": None},
            )
        else:
            new_ids.add(candidate["target_identity"])

    strict = store.health_candidates(now=NOW, limit=240, admission_max_age_hours=48)
    ordinary_tail = store.health_candidates(
        now=NOW, limit=240, admission_max_age_hours=48, rotate_saturated_ordinary=True,
    )
    ordinary = store.health_candidates(
        now=NOW, limit=240, admission_max_age_hours=48, rotate_saturated_ordinary=True,
        interleave_runtime_first_probes=True,
    )
    assert len(strict) == len(ordinary) == len(ordinary_tail) == 240
    assert ordinary_tail[:228] == strict[:228]
    assert all(row["health_selection_reason"] == "new_candidate" for row in ordinary_tail[228:])
    assert {row["target_identity"] for row in ordinary} == {
        row["target_identity"] for row in ordinary_tail
    }
    assert all(row["health_selection_reason"] == "expiry_guard" for row in strict)
    urgent = [row for row in ordinary if row["health_selection_reason"] == "expiry_guard"]
    fresh = [row for row in ordinary if row["health_selection_reason"] == "new_candidate"]
    assert urgent == strict[:228]
    assert len(fresh) == 12
    assert len({row["target_identity"] for row in ordinary}) == 240
    assert [i for i, row in enumerate(ordinary) if row["health_selection_reason"] == "new_candidate"] == list(range(9, 240, 20))[:12]

    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps(_base_registry().model_dump(mode="json")))
    clock = 0
    calls = []
    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: clock)

    def probe(_self, candidate):
        nonlocal clock
        clock += 5
        calls.append(candidate["target_identity"])
        return {"classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True, "error": None}

    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)
    report = run_once(
        database=database, base_registry_path=registry_path, output=tmp_path / "report.json",
        max_health_checks=240, skip_discovery=True, enable_headcountlabs=False, now=NOW,
        ordinary_runtime_budget_seconds=150,
    )
    assert calls == [row["target_identity"] for row in ordinary[:30]]
    assert len(set(calls) & new_ids) == 2
    assert report["health"]["checked"] == 30
    assert report["health"]["selected"] == 240
    assert report["health"]["deferred_due_to_runtime"] == 210
    assert report["health"]["selection_reasons"] == {"expiry_guard": 28, "new_candidate": 2}
    assert report["health"]["newly_admitted"] == 2
    admitted = {row.target_identity for row in store.admitted_targets(now=NOW)}
    assert admitted & new_ids == set(calls) & new_ids
    due = store.health_candidates(now=NOW, limit=240, admission_max_age_hours=48)
    assert not set(calls).intersection(row["target_identity"] for row in due)


def test_common_crawl_runtime_defer_preserves_cursor_and_rolls_back_page(tmp_path, monkeypatch):
    exercise_common_crawl_budget_rollback(
        SourceDiscoveryStore(SQLiteRepository(tmp_path / "budget.sqlite3")), monkeypatch,
    )


def exercise_common_crawl_budget_rollback(store, monkeypatch):
    clock = 0
    calls = []
    phases = []
    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: clock)
    queries = (
        DiscoveryQuery("first", "job-boards.greenhouse.io/*"),
        DiscoveryQuery("second", "jobs.lever.co/*"),
        DiscoveryQuery("third", "jobs.ashbyhq.com/*"),
    )
    def handler(request):
        calls.append(request.url)
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 2})
        pattern = request.url.params["url"]
        urls = {
            queries[0].pattern: ["https://job-boards.greenhouse.io/first/jobs/1"],
            queries[1].pattern: ["https://jobs.lever.co/a/12345678-1234-1234-1234-123456789abc",
                                 "https://jobs.lever.co/b/12345678-1234-1234-1234-123456789abd"],
            queries[2].pattern: ["https://jobs.ashbyhq.com/c/12345678-1234-1234-1234-123456789abc"],
        }[pattern]
        return httpx.Response(200, text="\n".join(json.dumps({"url": url}) for url in urls))
    observe = store._observe_one
    def timed_observe(connection, value):
        nonlocal clock
        result = observe(connection, value)
        if value["query_id"] == "second":
            clock = 11
        return result
    monkeypatch.setattr(store, "_observe_one", timed_observe)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=queries, delay_seconds=0,
            deadline=10, stage_progress=lambda phase, count: phases.append((phase, count))).discover(
                base_target_identities=set(), observed_at=NOW)
        assert report["queries_succeeded"] == 1
        assert report["queries_skipped"] == 2
        assert report["new_targets"] == report["evidence_rows_inserted"] == 1
        assert report["queries"][1]["reason"] == "runtime_budget"
        assert phases[-1] == ("cc_observe", 1)
        first = store.get_cursor(discovery_source="commoncrawl-cdx", query_id="first")
        assert first is not None
        for query in queries[1:]:
            assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id=query.query_id) is None
        assert store.summary(now=NOW)["discovered_targets"] == 1
        assert all(request.params.get("url") != queries[2].pattern for request in calls)
        monkeypatch.setattr(store, "_observe_one", observe)
        clock = 0
        resumed = CommonCrawlDiscovery(client, store, queries=queries[1:], delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
        assert resumed["queries_succeeded"] == 2
        assert resumed["new_targets"] == resumed["evidence_rows_inserted"] == 3
        assert store.summary(now=NOW)["discovered_targets"] == 4


def test_common_crawl_stream_runtime_stops_before_page_observation(tmp_path, monkeypatch):
    clock = 0
    calls = []
    closed = []
    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: clock)
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "stream.sqlite3"))
    queries = (
        DiscoveryQuery("slow", "job-boards.greenhouse.io/*"),
        DiscoveryQuery("next", "jobs.lever.co/*"),
    )
    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal clock
            yield b'{"url":"https://job-boards.greenhouse.io/slow/jobs/1"}\n'
            clock = 11
            yield b'{"url":"https://job-boards.greenhouse.io/slow/jobs/2"}\n'
            pytest.fail("stream read continued after deadline")
        def close(self):
            closed.append(True)
    def handler(request):
        calls.append(request.url)
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 1})
        return httpx.Response(200, stream=SlowStream())
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=queries, delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
    assert closed
    assert len(calls) == 3
    assert report["queries_skipped"] == 2
    assert all(q["reason"] == "runtime_budget" for q in report["queries"])
    assert store.summary(now=NOW)["discovered_targets"] == 0
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="slow") is None


def test_ordinary_common_crawl_deadline_leaves_workable_health_time(tmp_path, monkeypatch):
    from job_scout import source_discovery
    from job_scout.reviewed_workable_seeds import REVIEWED_WORKABLE_BOARDS
    clock = 0
    attempts = []
    probes = []
    reviewed_at = datetime(2027, 1, 2, 8, 0, tzinfo=UTC)
    monkeypatch.setattr(source_discovery, "monotonic", lambda: clock)
    registry = tmp_path / "registry.json"
    registry.write_text(_base_registry().model_dump_json())
    real_client = httpx.Client
    def handler(request):
        nonlocal clock
        attempts.append(str(request.url))
        assert request.url.path == "/collinfo.json"
        clock = 301
        return httpx.Response(503)
    def client_factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)
    monkeypatch.setattr(source_discovery.httpx, "Client", client_factory)
    def probe(_self, candidate, *, request_guard=None):
        assert request_guard is not None and request_guard()
        probes.append(candidate["target_identity"])
        return {"classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True, "error": None}
    monkeypatch.setattr(SourceAdmissionProbe, "probe", probe)
    report = run_once(database=tmp_path / "db.sqlite", base_registry_path=registry,
        output=tmp_path / "report.json", max_health_checks=4, enable_headcountlabs=False,
        now=reviewed_at, ordinary_runtime_budget_seconds=1200)
    assert len(attempts) == 1
    assert report["discovery"]["status"] == "partial"
    assert report["discovery"]["queries_skipped"] == len(DISCOVERY_QUERIES)
    assert report["health"]["newly_admitted"] == 4
    assert set(probes) == {f"workable:{board}" for board in REVIEWED_WORKABLE_BOARDS}


def test_common_crawl_committed_page_is_replayable_without_cursor_on_deadline(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: clock)
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "commit.sqlite3"))
    query = DiscoveryQuery("gh", "job-boards.greenhouse.io/*")
    observe = store.observe_candidates
    def commit_then_elapsed(values, **kwargs):
        nonlocal clock
        result = observe(values, **kwargs)
        clock = 10
        return result
    monkeypatch.setattr(store, "observe_candidates", commit_then_elapsed)
    def handler(request):
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 2})
        return httpx.Response(200, text='{"url":"https://job-boards.greenhouse.io/replay/jobs/1"}\n')
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=(query,), delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
        assert report["queries"][0]["reason"] == "runtime_budget_after_page_commit"
        assert report["new_targets"] == report["evidence_rows_inserted"] == 1
        assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="gh") is None
        monkeypatch.setattr(store, "observe_candidates", observe)
        clock = 0
        replay = CommonCrawlDiscovery(client, store, queries=(query,), delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
        assert replay["queries_succeeded"] == 1
        assert replay["new_targets"] == replay["evidence_rows_inserted"] == 0
        assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="gh") is not None


def test_common_crawl_runtime_expiry_during_retry_pause_never_retries(tmp_path, monkeypatch):
    from job_scout import source_discovery
    clock = 0
    attempted = []
    monkeypatch.setattr(source_discovery, "monotonic", lambda: clock)
    def sleep(seconds):
        nonlocal clock
        clock += seconds
    monkeypatch.setattr(source_discovery.time, "sleep", sleep)
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "retry.sqlite3"))
    query = DiscoveryQuery("gh", "job-boards.greenhouse.io/*")
    def handler(request):
        nonlocal clock
        attempted.append(request.url)
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        clock = 9
        return httpx.Response(503)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=(query,), delay_seconds=2,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
    assert clock == 10  # Sleep was capped, not followed by a new request.
    assert len(attempted) == 2
    assert report["queries_skipped"] == 1 and report["queries_failed"] == 0
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="gh") is None


def test_common_crawl_runtime_stream_decoding_preserves_complete_page(tmp_path, monkeypatch):
    import gzip
    monkeypatch.setattr("job_scout.source_discovery.monotonic", lambda: 0)
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "gzip.sqlite3"))
    query = DiscoveryQuery("gh", "job-boards.greenhouse.io/*")
    packed = gzip.compress(b'{"url":"https://job-boards.greenhouse.io/compressed/jobs/123456"}\n')
    class CompressedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield packed[:12]
            yield packed[12:]
    def handler(request):
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 1})
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=CompressedStream())
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=(query,), delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
    assert report["queries_succeeded"] == 1 and report["new_targets"] == 1
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="gh") is not None

@pytest.mark.parametrize("encoding,body,expected", [
    ("identity", b"a" * 128, "ok"),
    ("identity", b"a" * 129, "exceeds byte limit"),
    ("gzip", b"a" * 128, "ok"),
    ("gzip", b"a" * 129, "exceeds byte limit"),
    ("gzip", b"truncated", "encoding incomplete"),
    ("gzip", bytes(range(128)), "exceeds byte limit"),
    ("gzip", b"first", "encoding invalid"),
    ("br", b"unknown", "encoding unsupported"),
])
def test_ordinary_common_crawl_bounds_raw_and_decoded_stream(monkeypatch, encoding, body, expected):
    import gzip

    from job_scout import source_discovery

    monkeypatch.setattr(source_discovery, "COMMON_CRAWL_MAX_BODY_BYTES", 128)
    monkeypatch.setattr(source_discovery, "monotonic", lambda: 0)
    wire = gzip.compress(body) if encoding == "gzip" else body
    if expected == "encoding incomplete":
        wire = wire[:-4]
    if expected == "encoding invalid":
        # Never accept only the first member of a multi-member gzip page.
        wire += gzip.compress(b"second")
    closed = []
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            for offset in range(0, len(wire), 11):
                yield wire[offset:offset + 11]
        def close(self):
            closed.append(True)

    def handler(request):
        assert request.headers["Accept-Encoding"] == "gzip, identity"
        return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=Stream())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        discovery = CommonCrawlDiscovery(client, None, delay_seconds=0, deadline=10)
        if expected == "ok":
            response = discovery._get_once("https://index.commoncrawl.org/fixture-index", params=None)
            assert response.content == body
        else:
            with pytest.raises(ValueError, match=expected):
                discovery._get_once("https://index.commoncrawl.org/fixture-index", params=None)
    assert closed


def test_common_crawl_buffered_bound_is_ordinary_only(monkeypatch):
    from job_scout import source_discovery
    monkeypatch.setattr(source_discovery, "COMMON_CRAWL_MAX_BODY_BYTES", 128)
    monkeypatch.setattr(source_discovery, "monotonic", lambda: 0)
    with httpx.Client(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, content=b"a" * 129)
    )) as client:
        ordinary = CommonCrawlDiscovery(client, None, delay_seconds=0, deadline=10)
        with pytest.raises(ValueError, match="exceeds byte limit"):
            ordinary._get_once("https://index.commoncrawl.org/fixture-index", params=None)
        legacy = CommonCrawlDiscovery(client, None, delay_seconds=0)
        assert legacy._get_once("https://index.commoncrawl.org/fixture-index", params=None).content == b"a" * 129


def test_ordinary_common_crawl_rejects_entire_oversized_page_and_keeps_other_queries(tmp_path, monkeypatch):
    from job_scout import source_discovery
    monkeypatch.setattr(source_discovery, "COMMON_CRAWL_MAX_PAGE_RECORDS", 2)
    monkeypatch.setattr(source_discovery, "monotonic", lambda: 0)
    store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "bounded.sqlite3"))
    queries = tuple(DiscoveryQuery(name, name) for name in ("first", "oversize", "last"))
    calls = []
    def handler(request):
        calls.append(request.url)
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[{"id": "CC-fixture", "cdx-api": "https://index.commoncrawl.org/fixture-index"}])
        if request.url.params.get("showNumPages"):
            return httpx.Response(200, json={"pages": 1})
        query = request.url.params["url"]
        total = 3 if query == "oversize" else 1
        return httpx.Response(200, text="\n".join(json.dumps({
            "url": f"https://job-boards.greenhouse.io/{query}{i}/jobs/{i+1}",
        }) for i in range(total)))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = CommonCrawlDiscovery(client, store, queries=queries, delay_seconds=0,
            deadline=10).discover(base_target_identities=set(), observed_at=NOW)
    assert [q["status"] for q in report["queries"]] == ["success", "failed", "success"]
    assert report["new_targets"] == report["evidence_rows_inserted"] == 2
    assert len(calls) == 7
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="first") is not None
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="oversize") is None
    assert store.get_cursor(discovery_source="commoncrawl-cdx", query_id="last") is not None
