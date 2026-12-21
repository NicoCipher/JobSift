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
    assert parse_job_first_sources(None) == ()
    assert parse_job_first_sources("") == ()
    assert parse_job_first_sources("none") == ()
    assert parse_job_first_sources("jobicy, none, jobicy") == ("jobicy",)
    with pytest.raises(ValueError, match="Unsupported job-first discovery source"):
        parse_job_first_sources("hiringcafe")

    monkeypatch.delenv("JOBSIFT_JOB_FIRST_SOURCES", raising=False)
    assert configured_job_first_sources() == ()
    monkeypatch.setenv("JOBSIFT_JOB_FIRST_SOURCES", "none")
    assert configured_job_first_sources() == ()
    monkeypatch.setenv("JOBSIFT_JOB_FIRST_SOURCES", "jobicy")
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
                return httpx.Response(500, text="server error")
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


def test_jobicy_lead_flows_through_discovery_verify_dedupe_to_ready_batch(
    tmp_path: Path,
) -> None:
    import csv

    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.domain.models import MatchDecision, SearchBrief, SourceTarget
    from job_scout.matching.matcher import match_job
    from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
    from job_scout.posting_freshness import OriginalPublicationProof
    from job_scout.storage.daily_batches import DailyBatchStore

    repo_root = Path(__file__).resolve().parents[1]
    us_brief = SearchBrief.model_validate_json(
        (repo_root / "config/search_briefs/taiwo_software_remote_us_v3.json").read_text(
            encoding="utf-8"
        )
    )
    base_registry = _write_base_registry(tmp_path / "base.json")
    db = tmp_path / "disposable.sqlite3"
    discovery_report_path = tmp_path / "discovery_report.json"
    ready_csv = tmp_path / "ready_to_deliver.csv"

    fresh_at = (NOW - timedelta(hours=6)).isoformat()
    estonia_at = (NOW - timedelta(hours=68, minutes=54)).isoformat()
    shared_desc = (
        "<p>We are hiring a fully remote Senior Software Engineer in the United States "
        "to design, build, test, and operate distributed backend APIs and platform services "
        "in Python and Go. You will partner closely with product engineering teams, "
        "own reliability metrics, improve automated deployment pipelines, review architecture "
        "proposals, mentor engineers, and ship durable customer-facing features every week.</p>"
    )
    unverified_desc = (
        "<p>We are hiring a fully remote Backend Developer in the United States "
        "to build billing pipelines in Go.</p>"
    )
    gh_boards = {
        "newco": {
            "meta": {"company": "NewCo"},
            "jobs": [
                {
                    "id": 101,
                    "title": "Senior Software Engineer",
                    "location": {"name": "Remote - United States"},
                    "absolute_url": "https://job-boards.greenhouse.io/newco/jobs/101",
                    "content": shared_desc,
                    "first_published": fresh_at,
                    "updated_at": fresh_at,
                },
                {
                    "id": 102,
                    "title": "Backend Developer",
                    "location": {"name": "Remote - United States"},
                    "absolute_url": "https://job-boards.greenhouse.io/newco/jobs/102",
                    "content": unverified_desc,
                    "first_published": None,
                    "updated_at": fresh_at,
                },
                {
                    "id": 103,
                    "title": "Senior Software Engineer",
                    "location": {"name": "Remote - United States"},
                    "absolute_url": "https://job-boards.greenhouse.io/newco/jobs/103",
                    "content": shared_desc,
                    "first_published": fresh_at,
                    "updated_at": fresh_at,
                },
            ],
        },
        "twilio": {
            "meta": {"company": "Twilio"},
            "jobs": [
                {
                    "id": 8494651,
                    "title": "Software Engineer (L2) Supernetwork",
                    "location": {"name": "Remote - Estonia"},
                    "absolute_url": "https://job-boards.greenhouse.io/twilio/jobs/8494651",
                    "content": "<p>Fully remote software engineering role based in Estonia.</p>",
                    "first_published": estonia_at,
                    "updated_at": estonia_at,
                }
            ],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobicy.com":
            if request.url.params.get("geo") == "usa":
                return httpx.Response(
                    200,
                    json=_jobicy_payload(
                        [
                            {
                                "id": 1001,
                                "url": "https://jobicy.com/jobs/1001-newco",
                                "jobTitle": "Senior Software Engineer",
                                "companyName": "NewCo",
                                "companySlug": "newco",
                                "jobDescription": "",
                                "pubDate": NOW.isoformat(),
                            },
                            {
                                "id": 1002,
                                "url": "https://jobicy.com/jobs/1002-newco-be",
                                "jobTitle": "Backend Developer",
                                "companyName": "NewCo",
                                "companySlug": "newco",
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
                            "id": 1003,
                            "url": "https://jobicy.com/jobs/1003-twilio",
                            "jobTitle": "Software Engineer Supernetwork",
                            "companyName": "Twilio",
                            "companySlug": "twilio",
                            "jobDescription": "",
                            "pubDate": NOW.isoformat(),
                        }
                    ]
                ),
            )
        if request.url.host == "boards-api.greenhouse.io":
            board = request.url.path.split("/")[3]
            if board in gh_boards:
                return httpx.Response(200, json=gh_boards[board])
        return httpx.Response(404)

    class _EmptyCommonCrawl:
        def __init__(self, client, store, delay_seconds=0.0):
            pass

        def discover(self, *, base_target_identities, observed_at):
            return {"source": "commoncrawl-cdx", "queries_failed": 0, "new_targets": 0}

    import job_scout.source_discovery as sd_mod

    original_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    # 1) Discovery + admission via real source_discovery.run_once with explicit Jobicy opt-in
    orig_client_cls = sd_mod.httpx.Client
    sd_mod.httpx.Client = _mock_client
    try:
        report = run_once(
            database=db,
            base_registry_path=base_registry,
            output=discovery_report_path,
            max_health_checks=10,
            discovery_delay_seconds=0.0,
            health_delay_seconds=0.0,
            now=NOW,
            discovery_factory=_EmptyCommonCrawl,
            job_first_sources=("jobicy",),
        )
    finally:
        sd_mod.httpx.Client = orig_client_cls

    assert report["discovery"]["job_first"]["status"] == "success"
    assert report["discovery"]["job_first"]["new_targets"] == 2
    assert report["health"]["newly_admitted"] == 2
    assert report["runtime_overlay"]["dynamic_admitted_targets"] == 2

    # Replay 10 min later does not re-poll or duplicate targets/evidence.
    repository = SQLiteRepository(db)
    store = SourceDiscoveryStore(repository)
    with httpx.Client(transport=httpx.MockTransport(handler)) as replay_client:
        replay = JobicyDiscovery(
            replay_client,
            store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(base_target_identities={"greenhouse:knownco"}, observed_at=NOW + timedelta(minutes=10))
    assert replay["status"] == "skipped"
    assert replay["new_targets"] == 0

    # 2) Existing GreenhouseCollector + real match_job verification on admitted targets
    collected_jobs = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as ats_client:
        collector = GreenhouseCollector(client=ats_client)
        for board, company in (("newco", "NewCo"), ("twilio", "Twilio")):
            result = collector.collect(
                SourceTarget(source="greenhouse", board_id=board, company=company)
            )
            collected_jobs.extend(result.jobs)

    assert len(collected_jobs) == 4
    by_key = {(job.source_board_id, job.source_job_id): job for job in collected_jobs}
    matches = {}
    for job in collected_jobs:
        repository.upsert_job(job)
        match = match_job(job, us_brief)
        repository.save_match(match)
        matches[(job.source_board_id, job.source_job_id)] = match

    # Estonia lead is NOT accepted as deliverable by current JobSift US brief / location.py.
    assert matches[("twilio", "8494651")].decision is MatchDecision.REJECT
    assert matches[("newco", "101")].decision in {
        MatchDecision.STRONG_MATCH,
        MatchDecision.POSSIBLE_MATCH,
    }
    assert matches[("newco", "102")].decision in {
        MatchDecision.STRONG_MATCH,
        MatchDecision.POSSIBLE_MATCH,
    }

    # Build OriginalPublicationProof ONLY when Greenhouse actually supplied first_published.
    # Missing first_published (job 102) gets NO proof, even though Jobicy's pubDate was NOW.
    proofs = tuple(
        OriginalPublicationProof(
            job_id=job.id,
            source=job.source,
            board=job.source_board_id,
            provider_posting_id=job.source_job_id,
            canonical_url=str(job.canonical_url),
            content_fingerprint=job.content_fingerprint,
            authority="greenhouse_direct_first_published",
            evidence_ref=str(job.canonical_url),
            original_at=job.posted_at,
            verified_at=NOW,
        )
        for job in collected_jobs
        if job.posted_at is not None
    )
    assert {p.job_id for p in proofs} == {
        by_key[("newco", "101")].id,
        by_key[("newco", "103")].id,
        by_key[("twilio", "8494651")].id,
    }

    # 3) Existing ready-to-deliver batch preparation + dedupe + replay safety
    ids = tuple(sorted(job.id for job in collected_jobs))
    batch_store = DailyBatchStore(repository)
    req = DailyBatchRequest(
        client_id=us_brief.client_id,
        destination=str(ready_csv),
        idempotency_key="jobicy-e2e-day-1",
        requested_quota=10,
        max_jobs_per_employer_per_batch=2,
        max_posting_age_hours=72,
        unknown_posting_age_policy=UnknownEligibilityPolicy.REJECT,
        freshness_evaluated_at=NOW,
        evidence_scope_id="jobicy-e2e-scope",
        evaluation_id="jobicy-e2e-eval-1",
        candidate_job_ids=ids,
        evidence_sha256=batch_store.evidence_digest(us_brief.client_id, ids),
        original_publication_proofs=proofs,
    )
    prepared = prepare_daily_batch(repository=repository, request=req)
    assert prepared.status == "prepared"
    assert prepared.selected_count == 1
    assert prepared.items[0].representative_job_id in {
        by_key[("newco", "101")].id,
        by_key[("newco", "103")].id,
    }
    assert prepared.counts.duplicate_postings_collapsed == 1  # 101 & 103 collapsed
    assert prepared.counts.unknown_age_suppressed_groups == 1  # 102 blocked (no first_published)
    assert prepared.counts.rejected_postings == 1  # Estonia twilio:8494651 rejected

    # Idempotent replay returns the exact same batch without duplicating.
    replayed = prepare_daily_batch(repository=repository, request=req)
    assert replayed.batch_id == prepared.batch_id
    assert replayed.selected_count == 1

    # Finalize to disposable CSV and verify only the verified US job appears.
    delivered = finalize_daily_batch(repository=repository, batch_id=prepared.batch_id)
    assert delivered.status == "delivered"
    with ready_csv.open(newline="", encoding="utf-8") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == 1
    assert csv_rows[0]["Company Name"] == "NewCo"
    assert csv_rows[0]["Job Link"] == "https://job-boards.greenhouse.io/newco/jobs/101"

    # A second run with a new idempotency key does not re-deliver the already delivered job.
    req_next = req.model_copy(
        update={
            "idempotency_key": "jobicy-e2e-day-2",
            "evaluation_id": "jobicy-e2e-eval-2",
        }
    )
    second_batch = prepare_daily_batch(repository=repository, request=req_next)
    assert second_batch.selected_count == 0
    assert second_batch.counts.previously_delivered_groups == 1


def test_parse_retry_after_seconds_http_date_and_fallbacks() -> None:
    from email.utils import format_datetime

    from job_scout.job_first_discovery import (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        JOBICY_MAX_RATE_LIMIT_COOLDOWN,
        parse_retry_after,
    )

    assert parse_retry_after("120", now=NOW) == (timedelta(seconds=120), "header_seconds")
    assert parse_retry_after("999999999", now=NOW) == (
        JOBICY_MAX_RATE_LIMIT_COOLDOWN,
        "header_seconds",
    )
    future_date = format_datetime(NOW + timedelta(minutes=90), usegmt=True)
    delta, src = parse_retry_after(future_date, now=NOW)
    assert src == "header_http_date"
    assert abs(delta.total_seconds() - 5400) < 2

    assert parse_retry_after(None, now=NOW) == (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        "default_missing",
    )
    assert parse_retry_after("", now=NOW) == (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        "default_missing",
    )
    assert parse_retry_after("0", now=NOW) == (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        "default_non_positive",
    )
    assert parse_retry_after("not-a-date", now=NOW) == (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        "default_invalid",
    )
    past_date = format_datetime(NOW - timedelta(minutes=5), usegmt=True)
    assert parse_retry_after(past_date, now=NOW) == (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        "default_past_date",
    )


def test_jobicy_429_with_retry_after_stops_other_region_and_persists_cooldown(
    tmp_path: Path,
) -> None:
    from job_scout.job_first_discovery import JOBICY_RATE_LIMIT_CURSOR_KEY

    db = tmp_path / "cooldown.sqlite3"
    calls: list[str] = []
    mode = {"status": 429}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "jobicy.com":
            if mode["status"] == 429:
                return httpx.Response(429, headers={"Retry-After": "7200"})
            return httpx.Response(200, json=_jobicy_payload([]))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first_store = SourceDiscoveryStore(SQLiteRepository(db))
        first = JobicyDiscovery(
            client,
            first_store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(base_target_identities=set(), observed_at=NOW)

    assert len(calls) == 1  # Stopped after usa 429; did NOT query europe.
    assert "geo=usa" in calls[0]
    assert first["status"] == "rate_limited"
    assert first["rate_limited"] is True
    assert first["regions_rate_limited"] == 1
    assert first["regions_skipped"] == 1
    assert first["regions"][1] == {"region": "europe", "status": "skipped", "reason": "rate_limited"}
    assert first["retry_after_until"] == (NOW + timedelta(seconds=7200)).isoformat()
    assert first_store.get_cursor(discovery_source=JOBICY_DISCOVERY_SOURCE, query_id="usa") is None
    assert first_store.get_cursor(discovery_source=JOBICY_DISCOVERY_SOURCE, query_id="europe") is None
    rl_cursor = first_store.get_cursor(
        discovery_source=JOBICY_DISCOVERY_SOURCE,
        query_id=JOBICY_RATE_LIMIT_CURSOR_KEY,
    )
    assert rl_cursor is not None
    assert rl_cursor["updated_at"] == (NOW + timedelta(seconds=7200)).isoformat()

    # Reopen DB to simulate a separate run during cooldown: zero HTTP requests.
    calls.clear()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        second_store = SourceDiscoveryStore(SQLiteRepository(db))
        second = JobicyDiscovery(
            client,
            second_store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(base_target_identities=set(), observed_at=NOW + timedelta(minutes=90))

    assert calls == []
    assert second["status"] == "skipped"
    assert second["rate_limited"] is True
    assert second["regions_skipped"] == 2

    # After cooldown expires, polling resumes for both regions.
    mode["status"] = 200
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        third_store = SourceDiscoveryStore(SQLiteRepository(db))
        third = JobicyDiscovery(
            client,
            third_store,
            candidate_parser=candidate_from_url,
            delay_seconds=0.0,
        ).discover(base_target_identities=set(), observed_at=NOW + timedelta(minutes=121))

    assert len(calls) == 2
    assert third["status"] == "success"
    assert third["regions_succeeded"] == 2


def test_jobicy_429_without_retry_after_keeps_other_sources_working(
    tmp_path: Path,
) -> None:
    from job_scout.job_first_discovery import (
        JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN,
        JOBICY_RATE_LIMIT_CURSOR_KEY,
    )

    base_registry = _write_base_registry(tmp_path / "base.json")
    db = tmp_path / "state.sqlite3"
    output = tmp_path / "report.json"
    jobicy_calls: list[str] = []
    cc_runs = {"count": 0}

    class _WorkingCommonCrawl:
        def __init__(self, client, store, delay_seconds=0.0):
            self.store = store

        def discover(self, *, base_target_identities, observed_at):
            cc_runs["count"] += 1
            cand = candidate_from_url("https://job-boards.greenhouse.io/otherco/jobs/42")
            assert cand is not None
            new_t, ev = self.store.observe_candidates(
                [
                    {
                        **cand,
                        "discovery_source": "commoncrawl-cdx",
                        "crawl_id": f"cc-{cc_runs['count']}",
                        "query_id": "greenhouse-global",
                        "captured_at": observed_at.strftime("%Y%m%d%H%M%S"),
                        "discovered_url": "https://job-boards.greenhouse.io/otherco/jobs/42",
                        "observed_at": observed_at,
                    }
                ]
            )
            return {
                "source": "commoncrawl-cdx",
                "queries_failed": 0,
                "new_targets": new_t,
                "evidence_rows_inserted": ev,
            }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobicy.com":
            jobicy_calls.append(str(request.url))
            return httpx.Response(429)  # No Retry-After header.
        if request.url.host == "boards-api.greenhouse.io" and "/otherco/" in request.url.path:
            return httpx.Response(200, json={"jobs": [{"id": 42}]})
        return httpx.Response(404)

    import job_scout.source_discovery as sd_mod

    original_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    orig_cls = sd_mod.httpx.Client
    sd_mod.httpx.Client = _mock_client
    try:
        first = run_once(
            database=db,
            base_registry_path=base_registry,
            output=output,
            max_health_checks=5,
            discovery_delay_seconds=0.0,
            health_delay_seconds=0.0,
            now=NOW,
            discovery_factory=_WorkingCommonCrawl,
            job_first_sources=("jobicy",),
        )
        second = run_once(
            database=db,
            base_registry_path=base_registry,
            output=output,
            max_health_checks=5,
            discovery_delay_seconds=0.0,
            health_delay_seconds=0.0,
            now=NOW + timedelta(minutes=30),
            discovery_factory=_WorkingCommonCrawl,
            job_first_sources=("jobicy",),
        )
    finally:
        sd_mod.httpx.Client = orig_cls

    # First run: Jobicy stopped after 1 request, applied default cooldown,
    # while Common Crawl + health admission succeeded uninterrupted.
    assert len(jobicy_calls) == 1
    assert first["discovery"]["job_first"]["status"] == "rate_limited"
    assert first["discovery"]["status"] == "partial"
    assert first["discovery"]["job_first"]["sources"]["jobicy"]["retry_after_until"] == (
        NOW + JOBICY_DEFAULT_RATE_LIMIT_COOLDOWN
    ).isoformat()
    assert first["health"]["newly_admitted"] == 1
    assert first["runtime_overlay"]["dynamic_admitted_targets"] == 1

    # Second run (30 min later): Jobicy stayed paused (no extra request),
    # while Common Crawl kept running.
    assert len(jobicy_calls) == 1
    assert cc_runs["count"] == 2
    assert second["discovery"]["job_first"]["status"] == "skipped"
    assert second["discovery"]["job_first"]["sources"]["jobicy"]["rate_limited"] is True
    assert second["runtime_overlay"]["dynamic_admitted_targets"] == 1

    store = SourceDiscoveryStore(SQLiteRepository(db))
    rl_cursor = store.get_cursor(
        discovery_source=JOBICY_DISCOVERY_SOURCE,
        query_id=JOBICY_RATE_LIMIT_CURSOR_KEY,
    )
    assert rl_cursor is not None
    assert rl_cursor["crawl_id"] == "retry-after-default_missing"
