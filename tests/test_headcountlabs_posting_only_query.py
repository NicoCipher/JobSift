"""Synthetic provider filter contract, no external requests or real job records."""
import json
from copy import deepcopy
from datetime import timedelta

import httpx
from test_headcountlabs_verify import _FORM, NOW, US_BRIEF, _hcl_record

from job_scout.headcountlabs import (
    HEADCOUNTLABS_DISCOVERY_SOURCE,
    HeadcountLabsDiscovery,
    build_title_advanced,
    extract_headcountlabs_lead,
)
from job_scout.headcountlabs_verify import verify_and_route_leads
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.source_discovery import run_once
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore


def test_posting_only_index_filter_transition_recovers_exact_verified_open_vacancy(tmp_path, monkeypatch):
    import socket

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    url = "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer"
    record = _hcl_record("posting-only", url, "smartrecruiters", source_posting_id="744000151")
    record["postings"][0]["application_url"] = {"state": "source_omitted"}
    # Index has the exact official listing URL, not explicit application URL.
    # Do not invent an index URL, date, or application check.
    record["postings"][0]["latest_application_check"] = None
    duplicate = deepcopy(record)
    duplicate["job_id"] = "posting-only-duplicate"
    url_less = deepcopy(record)
    url_less["job_id"] = "no-url"
    url_less["postings"][0]["posting_url"] = {"state": "source_omitted"}
    records = [record, duplicate, url_less]
    calls = []
    def handler(request):
        calls.append(request.url)
        assert request.method == "GET"
        if request.url.host == "api.headcountlabs.com":
            if request.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            match = (request.url.params.get("country") == "US"
                     and request.url.params.get("has_application_url") != "true"
                     and "updated_since" not in request.url.params)
            page = records if match else []
            if request.url.path == "/v1/jobs/count":
                return httpx.Response(200, json={"count": len(page)})
            assert request.url.path == "/v1/jobs"
            assert len(page) <= int(request.url.params["limit"])
            return httpx.Response(200, json={"data": page, "next_cursor": None},
                                  headers={"X-Data-Records-Charged": str(len(page))})
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": "744000151", "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(), "postingUrl": url,
                "applyUrl": url + "/apply", "company": {"identifier": "AcmeCo", "name": "Acme Corp"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote US software engineer"}}},
            })
        assert str(request.url) == url + "/apply"
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    registry = ProductionSourceRegistry(
        registry_id="synthetic-registry", target_universe_git_blob_sha="a"*40,
        health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"smartrecruiters": 1}, targets=[
            ProductionTarget(target_identity="smartrecruiters:acmeco", source="smartrecruiters",
                             coordinates={"board": "acmeco"}, company_hint="Acme Corp",
                             health_current_postings=1, health_inventory_exact=True)
        ],
    )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(registry.model_dump_json())
    original_client = httpx.Client
    monkeypatch.setattr("job_scout.source_discovery.httpx.Client",
                        lambda **kw: original_client(transport=httpx.MockTransport(handler), **kw))
    db = tmp_path / "normal.sqlite3"
    store = SourceDiscoveryStore(create_repository(db))
    legacy_scope = {"countries": ["US"], "title": build_title_advanced(US_BRIEF)}
    store.set_cursor(
        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us",
        crawl_id=json.dumps({
            "mode": "filtered-list-v1", "scope": legacy_scope, "started_at": NOW.isoformat(),
            "previous_started_at": None, "chunk": 0, "cursor": None, "page_limit": None,
            "complete": False,
        }), page=0, pages=1, updated_at=NOW,
    )
    def run(at):
        report = run_once(
            database=db, base_registry_path=registry_path, output=tmp_path / "normal-report.json",
            now=at, max_health_checks=40, enable_headcountlabs=True,
            discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
            headcountlabs_factory=lambda *args, **kwargs: HeadcountLabsDiscovery(*args, delay_seconds=0, **kwargs),
        )["headcountlabs"]
        state = json.loads(store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
                                            query_id="region:us")["crawl_id"])
        requests = tuple(calls)
        calls.clear()
        return report, state, requests

    old, old_state, old_requests = run(NOW)
    assert old["persisted_jobs"] == old["employer_requests_sent"] == old["records_consumed"] == 0
    assert all(u.host == "api.headcountlabs.com" for u in old_requests)
    assert any(u.path == "/v1/jobs/count" and u.params.get("has_application_url") == "true" for u in old_requests)
    assert old_state["complete"] is True and old_state["scope"] == legacy_scope

    widened, new_state, new_requests = run(NOW + timedelta(minutes=1))
    assert widened["persisted_jobs"] == widened["employer_requests_sent"] == 1
    assert widened["records_consumed"] == 3
    assert widened["monthly_records_used"] == old["monthly_records_used"] + 3
    assert widened["duplicate_leads"] == 1
    assert widened["failures_by_reason"]["missing_url"] == 1
    assert sum(u.host == "api.smartrecruiters.com" for u in new_requests) == 1
    us_query = [u for u in new_requests if u.host == "api.headcountlabs.com" and
                u.path in ("/v1/jobs/count", "/v1/jobs") and u.params.get("country") == "US"]
    assert len(us_query) == 2
    assert all("has_application_url" not in u.params and "updated_since" not in u.params for u in us_query)
    assert new_state["scope"] == legacy_scope | {
        "url_filter": "exact_url_local_v1", "posting_selection": "admitted_sibling_v1",
    }
    assert new_state["complete"] is True
    assert new_state["started_at"] == (NOW + timedelta(minutes=1)).isoformat()

    after, after_state, after_requests = run(NOW + timedelta(minutes=2))
    assert after["persisted_jobs"] == after["employer_requests_sent"] == after["records_consumed"] == 0
    assert after["monthly_records_used"] == widened["monthly_records_used"]
    assert after_state["scope"] == new_state["scope"] and after_state["complete"] is True
    assert after_state["previous_started_at"] == new_state["started_at"]
    assert any(u.path == "/v1/jobs/count" and u.params.get("country") == "US" and
               u.params.get("updated_since") == (NOW - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
               for u in after_requests)

    # Normal inventory retains the distinct employer job only once.
    with create_repository(db).connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    # Same record, unchanged existing detailed verification and actual form:
    # proves cheap provider filter is not a necessary eligibility restriction.
    lead = extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=US_BRIEF)
    assert lead.rejection_reason is None and lead.source_url_field == "posting_url"
    calls.clear()
    with original_client(transport=httpx.MockTransport(handler)) as client:
        proof = verify_and_route_leads(
            [lead, lead], repository=create_repository(tmp_path / "proof.sqlite3"),
            brief=US_BRIEF, now=NOW, client=client, max_employer_requests=8,
            check_application_forms=True, destination=tmp_path / "review.csv",
        )
    assert proof["selected_for_review"] == 1
    assert list(proof["application_proofs"].values()) == ["visible_application_controls"]
    assert all(u.host != "api.headcountlabs.com" for u in calls)


def test_new_overlap_cannot_exceed_existing_monthly_cap_or_reset_pinned_cursor(tmp_path):
    store = SourceDiscoveryStore(create_repository(tmp_path / "cap.sqlite3"))
    old_scope = {"countries": ["US"], "title": build_title_advanced(US_BRIEF)}
    store.set_cursor(
        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us",
        crawl_id=json.dumps({
            "mode": "filtered-list-v1", "scope": old_scope, "started_at": NOW.isoformat(),
            "previous_started_at": None, "chunk": 1, "cursor": None, "page_limit": None,
            "complete": True,
        }), page=0, pages=1, updated_at=NOW,
    )
    record = _hcl_record("one", "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer", "smartrecruiters")
    record["postings"][0]["application_url"] = {"state": "source_omitted"}
    calls = []
    def handler(request):
        calls.append(request.url)
        assert "has_application_url" not in request.url.params
        assert "updated_since" not in request.url.params
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 3})
        assert request.url.path == "/v1/jobs"
        assert request.url.params["limit"] == "1"
        return httpx.Response(200, json={"data": [record], "next_cursor": "overlap-next"},
                              headers={"X-Data-Records-Charged": "1"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run(month_used, at):
            return HeadcountLabsDiscovery(
                client, store, api_key="fixture-key", enabled=True, delay_seconds=0,
                monthly_record_cap=2, max_records_per_run=2,
            )._discover_region(
                region="us", countries=("US",), brief=US_BRIEF,
                base_target_identities={"smartrecruiters:acmeco"}, now=at,
                month_used=month_used, remaining_run_records=2,
            )
        result, used, remaining = run(1, NOW + timedelta(minutes=1))
        assert used == 2 and remaining == 1 and result["records_consumed"] == 1
        assert result["stopped_reason"] == "quota_or_run_record_cap"
        assert len(calls) == 2
        cursor = store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")
        state = json.loads(cursor["crawl_id"])
        assert state["scope"] == old_scope | {"url_filter": "exact_url_local_v1"}
        assert state["cursor"] == "overlap-next" and state["page_limit"] == 1 and state["complete"] is False
        again, used, remaining = run(2, NOW + timedelta(minutes=2))
        assert again["records_consumed"] == 0 and used == 2 and remaining == 2
        assert len(calls) == 2
        assert store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us") == cursor
