"""Only recover a pinned continuation after a successful empty/low-yield peer."""
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_headcountlabs import NOW, _configured_europe_fixture, _hcl_job, _store, _usage_payload
from test_headcountlabs_verify import US_BRIEF, _hcl_record

from job_scout.headcountlabs import (
    HEADCOUNTLABS_DISCOVERY_SOURCE,
    MONTHLY_RECORD_CAP,
    HeadcountLabsDiscovery,
)
from job_scout.headcountlabs_verify import _europe_rehearsal_brief, run_live_job_level_check
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.source_discovery import run_once
from job_scout.storage.factory import create_repository


@pytest.mark.parametrize("scenario", [
    "empty_peer", "peer_one", "peer_pending", "first_pending", "peer_429", "request_cap", "daily_cap",
    "month_cap", "month_floor_jump", "day_rollover", "throttle_rollover", "changed_cursor", "scoped",
])
def test_reclaim_only_exact_fitting_continuation_under_existing_cap(tmp_path, scenario):
    import json

    store = _store(tmp_path)
    calls = []
    pinned = {}
    routed = []
    offsets = {"US": 0, "DE": 0}
    provider_used = MONTHLY_RECORD_CAP - 31 if scenario in {"month_cap", "month_floor_jump"} else 0
    cap = 60
    clock_at = NOW + timedelta(days=1 if scenario == "day_rollover" else 0)
    cursor_before_reclaim = None

    def handler(request):
        nonlocal provider_used
        params = dict(request.url.params)
        if request.url.path == "/v1/usage/analytics":
            calls.append((request.url.path, None, None))
            return httpx.Response(200, json=_usage_payload(provider_used))
        country = params["country"]
        cursor = params.pop("cursor", None)
        calls.append((request.url.path, country, cursor))
        if request.url.path == "/v1/jobs/count":
            if country == "DE" and scenario == "peer_429":
                return httpx.Response(429, json={"error": {"code": "rate_limited"}})
            if country == "DE" and scenario == "changed_cursor":
                existing = store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")
                state = json.loads(existing["crawl_id"])
                state["cursor"] = "changed-by-other-run"
                store.set_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us",
                                 crawl_id=json.dumps(state), page=0, pages=1, updated_at=NOW)
            count = 100 if country == "US" else int(scenario in {"peer_one", "peer_pending"})
            headers = {"X-Data-Requests-Remaining": "0"} if country == "DE" and scenario == "daily_cap" else {}
            if country == "DE" and scenario == "month_floor_jump":
                # Other provider usage advanced while the peer was counted.
                provider_used = MONTHLY_RECORD_CAP - 1
                headers["X-Data-Records-Used"] = str(provider_used)
            return httpx.Response(200, json={"count": count}, headers=headers)
        assert request.url.path == "/v1/jobs"
        if country == "US":
            if cursor:
                assert cursor == f"US-{offsets[country]}"
                assert params == pinned[country]  # exact filter/projection/page size
            else:
                pinned[country] = params
        limit = int(params["limit"])
        offset = offsets[country]
        page = [_hcl_job(f"{country}-{i}", country=country) for i in range(offset, offset+limit)]
        offsets[country] += limit
        provider_used += limit
        return httpx.Response(200, json={"data": page, "next_cursor": f"US-{offsets[country]}" if country == "US" else None},
                              headers={"X-Data-Records-Charged": str(limit)})

    def route(leads, brief, at):
        routed.extend((lead.region, lead.job_id) for lead in leads)
        if leads and ((scenario == "peer_pending" and leads[0].region == "eu")
                      or (scenario == "first_pending" and leads[0].region == "us")):
            return {"retry_required": 1}
        return {"employer_requests_sent": len(leads)}

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        runner = HeadcountLabsDiscovery(
            client, store, api_key="fixture-key", enabled=True, delay_seconds=0,
            max_records_per_run=cap, max_requests_per_run=4 if scenario == "request_cap" else 40,
            eu_brief=_configured_europe_fixture(), allow_unconfigured_europe=False,
            lead_handler=route, clock=lambda: clock_at,
            **({"only_region": "us", "publication_cursor_scope": "a"*64} if scenario == "scoped" else {}),
        )
        if scenario == "throttle_rollover":
            original_throttle = runner._throttle

            def rollover_during_throttle():
                nonlocal clock_at, cursor_before_reclaim
                original_throttle()
                if len(calls) == 4:
                    cursor_before_reclaim = store.get_cursor(
                        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us",
                    )
                    clock_at += timedelta(days=1)

            runner._throttle = rollover_during_throttle
        result = runner.discover(base_target_identities={"greenhouse:acme"}, observed_at=NOW)
    assert result["records_consumed"] == sum(offsets.values()) <= cap
    assert result["monthly_records_used"] == provider_used <= MONTHLY_RECORD_CAP
    assert result["requests_sent"] == len(calls) <= runner.max_requests_per_run
    assert len(routed) == len(set(routed))  # no duplicate refetch or employer route
    us_lists = [call for call in calls if call[:2] == ("/v1/jobs", "US")]
    if scenario == "empty_peer":
        assert us_lists == [("/v1/jobs", "US", None), ("/v1/jobs", "US", "US-30")]
        assert result["records_consumed"] == result["employer_requests_sent"] == 60
        assert result["regions"]["us"]["records_consumed"] == 60
        assert result["regions"]["us"]["raw_leads"] == 60
        assert result["regions"]["eu"]["status"] == "success"
        assert len(calls) == 5
    elif scenario == "month_cap":
        assert us_lists == [("/v1/jobs", "US", None), ("/v1/jobs", "US", "US-15")]
        assert result["records_consumed"] == 30 and result["monthly_records_remaining_in_cap"] == 1
        assert len(calls) == 5
    elif scenario == "scoped":
        assert result["records_consumed"] == 60 and len(us_lists) == 1
        assert result["regions"]["eu"]["reason"] == "other_scope_slot"
    else:
        assert len(us_lists) == 1
        assert result["regions"]["us"]["stopped_reason"] in {"quota_or_run_record_cap", "employer_verification_pending"}
        if scenario == "peer_one":
            assert result["regions"]["eu"]["raw_leads"] == 1 and result["records_consumed"] == 31
        if scenario == "throttle_rollover":
            assert cursor_before_reclaim is not None
            assert store.get_cursor(
                discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us",
            ) == cursor_before_reclaim
            assert result["records_consumed"] == 30
            assert result["requests_sent"] == 4
            assert result["regions"]["us"]["status"] == "partial"
            assert result["regions"]["eu"]["status"] == "success"
        if scenario == "changed_cursor":
            existing = store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")
            assert json.loads(existing["crawl_id"])["cursor"] == "changed-by-other-run"


def _record(index):
    posting = 744000151000 + index
    canonical = f"https://jobs.smartrecruiters.com/Board{index}/{posting}-software-engineer"
    return _hcl_record(f"lead-{index}", canonical, "smartrecruiters",
                       employer=f"Fixture Employer {index}", source_posting_id=str(posting))


def _handlers(now, hcl_calls, ats_calls):
    pinned = {}
    def hcl(request):
        params = dict(request.url.params)
        hcl_calls.append((request.url.path, params.get("country"), params.get("cursor")))
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 8 if params["country"] == "US" else 0})
        assert request.url.path == "/v1/jobs" and params["country"] == "US"
        cursor = params.pop("cursor", None)
        assert int(params["limit"]) == 2
        if cursor:
            assert cursor == "US-2" and params == pinned["US"]
        else:
            pinned["US"] = params
        offset = 2 if cursor else 0
        return httpx.Response(200, json={"data": [_record(i) for i in range(offset, offset+2)],
                                         "next_cursor": f"US-{offset+2}"},
                              headers={"X-Data-Records-Charged": "2"})

    def ats(request):
        ats_calls.append(str(request.url))
        assert request.method == "GET"
        if request.url.host == "api.smartrecruiters.com":
            board, posting = request.url.path.split("/")[-3::2]
            index = int(board.removeprefix("board"))
            canonical = f"https://jobs.smartrecruiters.com/Board{index}/{posting}-software-engineer"
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": (now - timedelta(hours=8)).isoformat(), "postingUrl": canonical,
                "applyUrl": canonical + "/apply", "company": {"identifier": f"Board{index}", "name": f"Fixture Employer {index}"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote US software engineer"}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume">'
                                      '<button type="submit">Submit</button></form>',
                              headers={"Content-Type": "text/html"})
    return hcl, ats


def test_actual_dual_normal_source_entrypoint_reclaims_unique_eligible_jobs(tmp_path, monkeypatch):
    hcl_calls, ats_calls = [], []
    hcl, ats = _handlers(NOW, hcl_calls, ats_calls)
    real_client = httpx.Client
    def handler(request):
        return hcl(request) if request.url.host == "api.headcountlabs.com" else ats(request)
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    monkeypatch.setattr("job_scout.source_discovery.httpx.Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr("job_scout.headcount_europe.load_active_europe_brief",
                        lambda *args, **kwargs: _europe_rehearsal_brief(US_BRIEF, ["DE"]))
    registry = ProductionSourceRegistry(
        registry_id="synthetic-registry", target_universe_git_blob_sha="a"*40,
        health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"smartrecruiters": 4}, targets=[
            ProductionTarget(target_identity=f"smartrecruiters:board{i}", source="smartrecruiters",
                             coordinates={"board": f"board{i}"}, company_hint=f"Fixture Employer {i}",
                             health_current_postings=1, health_inventory_exact=True)
            for i in range(4)
        ],
    )
    path = tmp_path / "registry.json"
    path.write_text(registry.model_dump_json())
    db = tmp_path / "normal.sqlite3"
    report = run_once(
        database=db, base_registry_path=path, output=tmp_path / "report.json", now=NOW, max_health_checks=16,
        enable_headcountlabs=True,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        headcountlabs_factory=lambda *args, **kwargs: HeadcountLabsDiscovery(
            *args, delay_seconds=0, clock=lambda: NOW, **kwargs),
    )["headcountlabs"]
    assert report["records_consumed"] == report["persisted_jobs"] == report["employer_requests_sent"] == 4
    assert len(ats_calls) == len(set(ats_calls)) == 4
    assert len(hcl_calls) == report["requests_sent"] == 5
    assert report["regions"]["us"]["raw_leads"] == 4 and report["regions"]["eu"]["status"] == "success"
    with create_repository(db).connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 4


def test_actual_dual_disposable_manual_reclaims_within_review_cap(tmp_path, monkeypatch):
    hcl_calls, ats_calls = [], []
    hcl, ats = _handlers(NOW, hcl_calls, ats_calls)
    # Clock is a controlled synthetic run-time observation, not an actual
    # provider/wall-clock claim about a historical fixture date.
    monkeypatch.setattr("job_scout.headcountlabs_verify.HeadcountLabsDiscovery",
                        lambda *args, **kwargs: HeadcountLabsDiscovery(*args, clock=lambda: NOW, delay_seconds=0, **kwargs))
    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as hc,
        httpx.Client(transport=httpx.MockTransport(ats)) as ac,
    ):
        report = run_live_job_level_check(
            api_key="fixture-key", now=NOW, max_records=4, max_employer_requests=8,
            hcl_client=hc, ats_client=ac, check_application_forms=True,
            europe_rehearsal_countries=["DE"], output=Path(tmp_path / "manual.json"),
        )
    assert report["production_writes"] is False
    assert report["record_cap"] == report["api_records_consumed"] == 4
    assert report["employer_requests_sent"] == len(ats_calls) == len(set(ats_calls)) == 8
    assert report["regions"]["us"]["indexed_leads"] == 4
    assert report["regions"]["us"]["eligible_review_count"] == 4
    assert report["regions"]["us"]["application_proofs"]["visible_application_controls"] == 4
    assert report["regions"]["eu"]["employer_requests_sent"] == 0
    assert report["regions"]["eu"]["indexed_leads"] == 0
    assert len(hcl_calls) == 5


@pytest.mark.parametrize("peer", ["empty_complete", "error", "nonempty", "partial", "rate_limited"])
def test_dual_manual_employer_slice_only_borrows_proven_empty_completed_peer(tmp_path, monkeypatch, peer):
    import job_scout.headcountlabs_verify as verification

    hcl_calls, ats_calls, caps = [], [], []
    hcl, ats = _handlers(NOW, hcl_calls, ats_calls)
    original_route = verification.verify_and_route_leads
    def route(leads, **kwargs):
        caps.append((kwargs["brief"].client_id, kwargs["max_employer_requests"], len(leads)))
        return original_route(leads, **kwargs)
    monkeypatch.setattr(verification, "verify_and_route_leads", route)
    monkeypatch.setattr(verification, "HeadcountLabsDiscovery",
                        lambda *args, **kwargs: HeadcountLabsDiscovery(*args, clock=lambda: NOW, delay_seconds=0, **kwargs))
    def handler(request):
        if request.url.params.get("country") == "DE":
            hcl_calls.append((request.url.path, "DE", request.url.params.get("cursor")))
            if request.url.path == "/v1/jobs/count":
                if peer == "error":
                    return httpx.Response(500)
                if peer == "rate_limited":
                    return httpx.Response(429, json={"error": {"code": "rate_limited"}})
                return httpx.Response(200, json={"count": 1 if peer in {"nonempty", "partial"} else 0})
            assert request.url.path == "/v1/jobs"
            # Use a known, nonmatching foreign record: it must not be treated
            # as proof that the peer search was empty merely because it fails
            # later eligibility. A partial result also pins its continuation.
            rec = _record(9)
            cursor = "DE-next" if peer == "partial" else None
            return httpx.Response(200, json={"data": [rec], "next_cursor": cursor},
                                  headers={"X-Data-Records-Charged": "1"})
        if request.url.path == "/v1/jobs" and request.url.params.get("country") == "US":
            hcl_calls.append((request.url.path, "US", request.url.params.get("cursor")))
            n = int(request.url.params["limit"])
            assert n == 1
            cursor = request.url.params.get("cursor")
            index = 0 if cursor is None else int(cursor.removeprefix("US-"))
            return httpx.Response(200, json={"data": [_record(index)], "next_cursor": f"US-{index+1}"},
                                  headers={"X-Data-Records-Charged": "1"})
        return hcl(request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as hc,
        httpx.Client(transport=httpx.MockTransport(ats)) as ac,
    ):
        report = run_live_job_level_check(
            api_key="fixture-key", now=NOW, max_records=3, max_employer_requests=8,
            hcl_client=hc, ats_client=ac, check_application_forms=True,
            europe_rehearsal_countries=["DE"], output=tmp_path / "manual.json",
        )
    assert report["employer_requests_sent"] <= 8
    assert caps[0][1] == (8 if peer == "empty_complete" else 4)
    assert sum(region["employer_requests_sent"] for region in report["regions"].values()) == len(ats_calls)
