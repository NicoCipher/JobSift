from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_scout.domain.models import (
    Job,
    RemoteStatus,
    UnknownEligibilityPolicy,
)
from job_scout.greenhouse_request import GreenhouseAttemptDenied
from job_scout.job_first_discovery import (
    JOBICY_ATTRIBUTION,
    JOBICY_DISCOVERY_SOURCE,
    JobicyDiscovery,
    candidate_slugs,
    configured_job_first_sources,
    confirm_board_identity,
    is_software_lead_title,
    parse_job_first_sources,
    run_job_first_discovery,
)
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.source_discovery import candidate_from_url, run_once
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 21, 17, 20, tzinfo=UTC)


def _store(tmp_path: Path) -> SourceDiscoveryStore:
    return SourceDiscoveryStore(SQLiteRepository(tmp_path / "discovery.sqlite3"))


def _write_base_registry(path: Path) -> Path:
    target = ProductionTarget(
        target_identity="greenhouse:knownco",
        source="greenhouse",
        coordinates={"board": "knownco"},
        company_hint="knownco",
        health_current_postings=2,
        health_inventory_exact=True,
    )
    registry = ProductionSourceRegistry(
        registry_id="base-test",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at="2026-12-20T00:00:00Z",
        target_counts_by_source={"greenhouse": 1},
        targets=[target],
    )
    path.write_text(json.dumps(registry.model_dump(mode="json")), encoding="utf-8")
    return path


def _jobicy_payload(jobs: list[dict]) -> dict:
    return {"success": True, "jobs": jobs}


def test_parse_and_env_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_job_first_sources(None) == ("jobicy",)
    assert parse_job_first_sources("") == ()
    assert parse_job_first_sources("none") == ()
    assert parse_job_first_sources("jobicy, none, jobicy") == ("jobicy",)
    with pytest.raises(ValueError, match="Unsupported job-first discovery source"):
        parse_job_first_sources("hiringcafe")

    monkeypatch.setenv("JOBSIFT_JOB_FIRST_SOURCES", "none")
    assert configured_job_first_sources() == ()
    monkeypatch.delenv("JOBSIFT_JOB_FIRST_SOURCES")
    assert configured_job_first_sources() == ("jobicy",)


def test_is_software_lead_title_filters_non_software_and_management() -> None:
    assert is_software_lead_title("Software Engineer (L2) Supernetwork")
    assert is_software_lead_title("Senior Full-Stack Software Engineer")
    assert is_software_lead_title("LLM Engineer — Post-Training (Remote - Serbia)")
    assert is_software_lead_title("QA Automation Engineer, Oracle ERP")
    assert not is_software_lead_title("Engineering Manager, Platform")
    assert not is_software_lead_title("Fire Protection Engineer")
    assert not is_software_lead_title("Senior Electrical Delivery Engineer")
    assert not is_software_lead_title("Senior Process Engineer (Power Generation)")
    assert not is_software_lead_title("Technical Support Engineer 3")
    assert not is_software_lead_title("Senior Solutions Engineer")


def test_candidate_slugs_and_identity_confirmation() -> None:
    assert candidate_slugs("MKS2 Technologies", "mks2-technologies") == (
        "mks2-technologies",
        "mks2technologies",
    )
    ok_meta, reason_meta = confirm_board_identity(
        company_name="Twilio",
        lead_titles=["Software Engineer Supernetwork"],
        board_titles=["Account Executive"],
        board_company_name="Twilio Inc.",
    )
    assert ok_meta and reason_meta.startswith("board_name:")

    ok_title, reason_title = confirm_board_identity(
        company_name="Twilio",
        lead_titles=["Software Engineer Supernetwork"],
        board_titles=["Software Engineer (L2) Supernetwork"],
    )
    assert ok_title and reason_title.startswith("title_overlap:")

    rejected, reason_rej = confirm_board_identity(
        company_name="Airtm",
        lead_titles=["Senior Backend Engineer, Payments"],
        board_titles=["Office Manager", "Brand Designer"],
    )
    assert not rejected and reason_rej == "no_identity_confirmation"


def test_jobicy_discovers_dedupes_rejects_collisions_and_preserves_attribution(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "jobicy.com":
            geo = request.url.params.get("geo")
            if geo == "usa":
                return httpx.Response(
                    200,
                    json=_jobicy_payload(
                        [
                            {
                                "id": 1,
                                "url": "https://jobicy.com/jobs/1-twilio",
                                "jobTitle": "Software Engineer Supernetwork",
                                "companyName": "Twilio",
                                "companySlug": "twilio",
                                "jobDescription": "",
                                "pubDate": NOW.isoformat(),
                            },
                            {
                                "id": 2,
                                "url": "https://jobicy.com/jobs/2-known",
                                "jobTitle": "Backend Engineer",
                                "companyName": "KnownCo",
                                "companySlug": "knownco",
                                "jobDescription": "",
                                "pubDate": NOW.isoformat(),
                            },
                            {
                                "id": 3,
                                "url": "https://jobicy.com/jobs/3-collision",
                                "jobTitle": "Senior Backend Engineer, Ledger",
                                "companyName": "WrongSlugCo",
                                "companySlug": "wrongslug",
                                "jobDescription": "",
                                "pubDate": NOW.isoformat(),
                            },
                            {
                                "id": 4,
                                "url": "https://jobicy.com/jobs/4-explicit",
                                "jobTitle": "Platform Engineer",
                                "companyName": "ExplicitCo",
                                "companySlug": "explicitco",
                                "jobDescription": "Apply: https://jobs.ashbyhq.com/explicitco/11111111-2222-3333-4444-555555555555",
                                "pubDate": NOW.isoformat(),
                            },
                            {
                                "id": 5,
                                "url": "https://jobicy.com/jobs/5-non-sw",
                                "jobTitle": "Fire Protection Engineer",
                                "companyName": "AcuTech",
                                "companySlug": "acutech",
                                "jobDescription": "",
                                "pubDate": NOW.isoformat(),
                            },
                        ]
                    ),
                )
            return httpx.Response(
                200,
                json=_jobicy_payload(
                    [
                        {
                            "id": 6,
                            "url": "https://jobicy.com/jobs/6-twilio-eu",
                            "jobTitle": "Software Engineer Supernetwork",
                            "companyName": "Twilio",
                            "companySlug": "twilio",
                            "jobDescription": "",
                            "pubDate": NOW.isoformat(),
                        }
                    ]
                ),
            )
        if request.url.host == "boards-api.greenhouse.io" and "/twilio/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "meta": {"company": "Twilio"},
                    "jobs": [{"id": 8494651, "title": "Software Engineer (L2) Supernetwork"}],
                },
            )
        if request.url.host == "api.lever.co" and "/wrongslug" in request.url.path:
            return httpx.Response(200, json=[{"text": "Dental Hygienist"}])
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = JobicyDiscovery(
            client,
            store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(
            base_target_identities={"greenhouse:knownco"},
            observed_at=NOW,
        )
        replay = JobicyDiscovery(
            client,
            store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(
            base_target_identities={"greenhouse:knownco"},
            observed_at=NOW + timedelta(minutes=10),
        )

    assert report["status"] == "success"
    assert report["attribution"] == JOBICY_ATTRIBUTION
    assert report["new_targets"] == 2  # greenhouse:twilio + ashby:explicitco (deduped across regions)
    assert report["evidence_rows_inserted"] == 2
    assert report["slug_collisions_rejected"] == 2  # wrongslug + wrongslugco
    assert report["companies_already_in_registry"] == 1
    assert report["rejected_non_software_or_missing_company"] == 1
    assert replay["status"] == "skipped"
    assert replay["new_targets"] == 0
    assert replay["regions_skipped"] == 2

    with store.repository.connect() as conn:
        rows = conn.execute(
            "SELECT target_identity,last_discovery_source FROM source_discovery_targets ORDER BY target_identity"
        ).fetchall()
        ev = conn.execute(
            "SELECT target_identity,discovery_source,query_id FROM source_discovery_evidence ORDER BY target_identity"
        ).fetchall()
    assert [(r["target_identity"], r["last_discovery_source"]) for r in rows] == [
        ("ashby:explicitco", JOBICY_DISCOVERY_SOURCE),
        ("greenhouse:twilio", JOBICY_DISCOVERY_SOURCE),
    ]
    assert any("https://jobicy.com/jobs/" in r["query_id"] for r in ev)
    assert not any("knownco" in url for url in calls)


def test_jobicy_region_failure_is_isolated_and_cursor_not_advanced(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobicy.com":
            if request.url.params.get("geo") == "usa":
                return httpx.Response(429, text="rate limited")
            return httpx.Response(
                200,
                json=_jobicy_payload(
                    [
                        {
                            "id": 9,
                            "url": "https://jobicy.com/jobs/9-everai",
                            "jobTitle": "LLM Engineer — Post-Training",
                            "companyName": "EverAI",
                            "companySlug": "everai",
                            "jobDescription": "",
                            "pubDate": NOW.isoformat(),
                        }
                    ]
                ),
            )
        if request.url.host == "api.ashbyhq.com" and "/everai" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": "99a612a3-aa8f-4e56-b095-99ee95bae706",
                            "jobUrl": "https://jobs.ashbyhq.com/everai/99a612a3-aa8f-4e56-b095-99ee95bae706",
                            "title": "LLM Engineer — Post-Training (Remote - Europe)",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = run_job_first_discovery(
            sources=("jobicy",),
            client=client,
            store=store,
            candidate_parser=candidate_from_url,
            base_target_identities=set(),
            observed_at=NOW,
            delay_seconds=0.0,
        )

    assert report["status"] == "partial"
    assert report["sources"]["jobicy"]["regions_failed"] == 1
    assert report["sources"]["jobicy"]["regions_succeeded"] == 1
    assert report["new_targets"] == 1
    assert store.get_cursor(discovery_source=JOBICY_DISCOVERY_SOURCE, query_id="usa") is None
    assert store.get_cursor(discovery_source=JOBICY_DISCOVERY_SOURCE, query_id="europe") is not None


def test_jobicy_catches_greenhouse_local_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)

    def deny(*args, **kwargs):
        raise GreenhouseAttemptDenied("held locally")

    monkeypatch.setattr("job_scout.job_first_discovery.greenhouse_request", deny)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobicy.com" and request.url.params.get("geo") == "europe":
            return httpx.Response(
                200,
                json=_jobicy_payload(
                    [
                        {
                            "id": 10,
                            "url": "https://jobicy.com/jobs/10-everai",
                            "jobTitle": "LLM Engineer — Post-Training",
                            "companyName": "EverAI",
                            "companySlug": "everai",
                            "jobDescription": "",
                            "pubDate": NOW.isoformat(),
                        }
                    ]
                ),
            )
        if request.url.host == "api.ashbyhq.com" and "/everai" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": "99a612a3-aa8f-4e56-b095-99ee95bae706",
                            "jobUrl": "https://jobs.ashbyhq.com/everai/99a612a3-aa8f-4e56-b095-99ee95bae706",
                            "title": "LLM Engineer — Post-Training (Remote - Europe)",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = JobicyDiscovery(
            client,
            store,
            candidate_parser=candidate_from_url,
            regions=("europe",),
            delay_seconds=0.0,
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert report["local_authorization_holds"] == {"before_egress": 1}
    assert report["new_targets"] == 1


def test_run_once_isolates_job_first_failure_and_admits_discovered_board(
    tmp_path: Path,
) -> None:
    base_registry = _write_base_registry(tmp_path / "base.json")
    db = tmp_path / "state.sqlite3"
    output = tmp_path / "report.json"

    class _FakeCommonCrawl:
        def __init__(self, client, store, delay_seconds=0.0):
            pass

        def discover(self, *, base_target_identities, observed_at):
            return {"source": "commoncrawl-cdx", "queries_failed": 0, "new_targets": 0}

    def _failing_job_first(**kwargs):
        return {"status": "failed", "enabled_sources": ["jobicy"], "sources": {"jobicy": {"status": "failed"}}, "new_targets": 0}

    report_fail = run_once(
        database=db,
        base_registry_path=base_registry,
        output=output,
        max_health_checks=5,
        discovery_delay_seconds=0.0,
        health_delay_seconds=0.0,
        now=NOW,
        discovery_factory=_FakeCommonCrawl,
        job_first_sources=("jobicy",),
        job_first_runner=_failing_job_first,
    )
    assert report_fail["discovery"]["status"] == "partial"
    assert report_fail["discovery"]["job_first"]["status"] == "failed"

    def _admit_runner(*, store, base_target_identities, observed_at, **kwargs):
        cand = candidate_from_url("https://job-boards.greenhouse.io/twilio/jobs/8494651")
        assert cand is not None
        store.observe_candidates(
            [
                {
                    **cand,
                    "discovery_source": JOBICY_DISCOVERY_SOURCE,
                    "crawl_id": "jobicy-test",
                    "query_id": "europe|https://jobicy.com/jobs/6-twilio-eu",
                    "captured_at": observed_at.strftime("%Y%m%d%H%M%S"),
                    "discovered_url": "https://job-boards.greenhouse.io/twilio/jobs/8494651",
                    "observed_at": observed_at,
                }
            ]
        )
        return {"status": "success", "enabled_sources": ["jobicy"], "sources": {"jobicy": {"status": "success"}}, "new_targets": 1}

    original_client = httpx.Client

    def _mock_client(*args, **kwargs):
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "boards-api.greenhouse.io" and "/twilio/" in request.url.path:
                return httpx.Response(200, json={"jobs": [{"id": 8494651}]})
            return httpx.Response(404)

        kwargs["transport"] = httpx.MockTransport(_handler)
        return original_client(*args, **kwargs)

    import job_scout.source_discovery as sd_mod

    orig = sd_mod.httpx.Client
    sd_mod.httpx.Client = _mock_client
    try:
        report_ok = run_once(
            database=db,
            base_registry_path=base_registry,
            output=output,
            max_health_checks=5,
            discovery_delay_seconds=0.0,
            health_delay_seconds=0.0,
            now=NOW,
            discovery_factory=_FakeCommonCrawl,
            job_first_sources=("jobicy",),
            job_first_runner=_admit_runner,
        )
    finally:
        sd_mod.httpx.Client = orig

    assert report_ok["discovery"]["status"] == "success"
    assert report_ok["health"]["newly_admitted"] == 1
    assert report_ok["runtime_overlay"]["dynamic_admitted_targets"] == 1


def test_board_date_never_proves_freshness() -> None:
    job = Job(
        id="ashby:everai:1",
        source="ashby",
        source_board_id="everai",
        source_job_id="1",
        company="EverAI",
        title="LLM Engineer",
        location_text="Remote - Ireland",
        remote_status=RemoteStatus.REMOTE,
        job_url="https://jobs.ashbyhq.com/everai/1",
        canonical_url="https://jobs.ashbyhq.com/everai/1",
        posted_at=NOW - timedelta(hours=2),
        content_fingerprint="f" * 64,
        last_seen_at=NOW,
    )
    disposition = delivery_posting_freshness_disposition(
        job=job,
        proof=None,
        require_original_proof=True,
        max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT,
        evaluated_at=NOW,
    )
    assert disposition == "posting_age_unknown"


def test_summary_includes_job_first_section() -> None:
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from source_discovery_run_summary import discovery_summary

    text = discovery_summary(
        {
            "discovery_version": "live-source-discovery-v1",
            "discovery": {
                "status": "success",
                "queries_failed": 0,
                "queries_skipped": 0,
                "job_first": {
                    "status": "success",
                    "enabled_sources": ["jobicy"],
                    "new_targets": 19,
                },
            },
            "health": {"checked": 20, "newly_admitted": 5},
        }
    )
    assert "### Job-first board discovery: success" in text
    assert "- Enabled sources: jobicy" in text
    assert "- New candidate targets queued: 19" in text
    assert "Board dates are never treated as original posting publication proof." in text
