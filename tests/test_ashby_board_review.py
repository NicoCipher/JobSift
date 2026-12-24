from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_deferred_review_evidence import _ashby, _pid
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_job34_paired_delivery import Sheet, destination

from job_scout.ashby_board_review import AshbyBoardReviewState, observe_ashby_board_review
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import persist_admitted_verified_leads, verify_and_route_leads
from job_scout.operator_clients import OperatorClientStore
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore


def _lead(i, *, board="acme", country="US"):
    record = _hcl_record(
        f"lead-{board}-{i}", f"https://jobs.ashbyhq.com/{board}/{_pid(i)}", "ashby",
        source_posting_id=_pid(i), country=country,
    )
    return extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=US_BRIEF)


def _row(i, *, board="acme", **changes):
    url = f"https://jobs.ashbyhq.com/{board}/{_pid(i)}"
    return {
        "id": _pid(i), "title": "Senior Software Engineer", "location": "Remote, United States",
        "isListed": True, "isRemote": True, "workplaceType": "Remote",
        "descriptionPlain": "Remote U.S. software engineering. Design backend systems.",
        "publishedAt": (NOW - timedelta(hours=8)).isoformat(), "jobUrl": url,
        "applyUrl": url + "/application", "address": {"postalAddress": {"addressCountry": "US"}},
    } | changes


def test_explicit_disposable_exact_review_reuses_one_board_and_never_persists(tmp_path):
    repo = create_repository(tmp_path / "isolated.sqlite3")
    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET" and request.url.host == "api.ashbyhq.com"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(200, json={"jobs": [_row(1), _row(2), _row(3)]})

    with httpx.Client(transport=httpx.MockTransport(handler), auth=("user", "credential")) as client:
        before = verify_and_route_leads(
            [_lead(1), _lead(2)], repository=repo, brief=US_BRIEF, now=NOW, client=client,
            destination=tmp_path / "before.csv", max_employer_requests=1,
        )
        assert not calls and before["selected_for_review"] == 0
        after = verify_and_route_leads(
            [_lead(1), _lead(2), _lead(1), _lead(5, board="unapproved")],
            repository=repo, brief=US_BRIEF, now=NOW, client=client, max_employer_requests=1,
            destination=tmp_path / "after.csv", ashby_review_state=AshbyBoardReviewState(),
            ashby_review_boards=frozenset({"acme"}),
        )
    assert len(calls) == after["employer_requests_sent"] == 1
    assert after["ashby_employer_review_count"] == 2
    assert after["verified_at_employer"] == after["selected_for_review"] == 0
    assert after["dispositions"]["ashby_duplicate_review"] == 1
    with repo.connect() as c:
        assert c.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize(("rows", "expected"), [
    ([_row(1), _row(1)], "ambiguous_identity"),
    ([_row(1, id=_pid(2))], "ambiguous_identity"),
    ([_row(1, applyUrl=f"https://jobs.ashbyhq.com/other/{_pid(1)}/application")], "ambiguous_identity"),
    ([_row(1, isListed=False)], "rejected_unlisted"),
    ([_row(1, isListed=None)], "listing_unproven"),
    ([_row(1, publishedAt=None)], "rejected_freshness"),
    ([_row(1, publishedAt=(NOW - timedelta(hours=73)).isoformat())], "rejected_freshness"),
    ([_row(1, workplaceType="Hybrid")], "rejected_brief"),
    ([_row(1, location="Germany", address={"postalAddress": {"addressCountry": "DE"}})], "rejected_brief"),
    ([_row(2)], "posting_not_observed"),
])
def test_ashby_exact_board_negative_controls(rows, expected):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": rows}))) as client:
        status, evidence, requests = observe_ashby_board_review(
            _lead(1), US_BRIEF, employer="Acme", now=NOW, client=client,
            state=AshbyBoardReviewState(), remaining_requests=1,
        )
    assert (status, evidence, requests) == (expected, None, 1)


def test_ashby_board_cap_and_throttle():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(429 if len(calls) == 2 else 200, json={"jobs": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        state = AshbyBoardReviewState()
        assert state.capture("first", client, NOW, 1)[1] == 1
        assert state.capture("first", client, NOW, 0)[1] == 0
        assert state.capture("second", client, NOW, 1)[0].status == "rate_limited"
        assert state.capture("third", client, NOW, 1)[0].status == "deferred_provider_throttled"
    assert len(calls) == 2


def test_archived_actual_ashby_record_is_not_promoted_to_fresh_verified_evidence():
    archived = json.loads(Path("tests/fixtures/ashby_audit_examples.json").read_text())
    measured = []
    for example in archived:
        board, row = example["board"], example["job"]
        # The preserved excerpt is employer data, but the Headcount lead
        # wrapper is synthetic; no original whole-board size is claimed.
        now = datetime.fromisoformat(row["publishedAt"]) + timedelta(hours=1)
        lead = extract_headcountlabs_lead(_hcl_record(
            f"archived-{board}", row["jobUrl"], "ashby", source_posting_id=row["id"],
        ), region="us", allowed_countries={"US"}, brief=US_BRIEF)
        response = httpx.Response(200, json={"jobs": [row]})
        with httpx.Client(transport=httpx.MockTransport(lambda _, r=response: r)) as client:
            status, evidence, requests = observe_ashby_board_review(
                lead, US_BRIEF, employer=board, now=now, client=client,
                state=AshbyBoardReviewState(), remaining_requests=1,
            )
        assert requests == 1 and evidence is None
        measured.append((board, len(response.content), status))
    assert all(status == "rejected_brief" for _, _, status in measured)
    print("Archived exact employer excerpts (synthetic board wrappers):", measured)


def test_registered_review_upgrades_index_evidence_without_resending_or_extending_ttl(tmp_path):
    repo = create_repository(tmp_path / "store.sqlite3")
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = US_BRIEF
    dest = destination(repo, brief.client_id, Sheet("ashby-review-fixture"))
    plan_id = "fixture-managed-plan"
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id, destination_id=dest.destination_id, sourcing_plan_id=plan_id,
        daily_quota=10, timezone="Africa/Lagos", status="active", delivery_mode="review",
    )
    OperatorClientStore(repo).upsert(
        client_id=brief.client_id, display_name="Fixture", destination_id=dest.destination_id,
        destination_name="Fake Sheet", sourcing_plan_id=plan_id, brief=brief,
    )
    profile = delivery_profile_control_id(brief.client_id, dest.destination_id)
    store = DeferredReviewStore(repo, profile_id=profile, key=b"r" * 32)
    approved = {"ashby:acme": "Acme"}
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": [_row(1), _row(2)]})

    lead = extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        baseline = persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client,
            approved_companies=approved, deferred_review_store=store,
        )
        assert baseline.get("private_deferred_review_stored") == 1 and not calls, baseline
        previous = store.read(as_of=NOW)[0]
        state = AshbyBoardReviewState()
        upgraded = persist_admitted_verified_leads(
            [lead, _lead(2), lead], repository=repo, brief=brief, now=NOW + timedelta(minutes=10),
            client=client, approved_companies=approved, deferred_review_store=store,
            ashby_review_state=state, ashby_remaining_requests=1,
        )
    assert len(calls) == upgraded["employer_requests_sent"] == 1
    assert upgraded["private_deferred_review_stored"] == 1  # Only the new identity; upgrade not a new row.
    assert upgraded["ashby_review_employer_review"] == 2 and upgraded["ashby_review_duplicate_review"] == 1
    assert upgraded["verified_jobs"] == upgraded["persisted_jobs"] == 0
    evidence = {str(e.provider_posting_id): e for e in store.read(as_of=NOW + timedelta(minutes=10))}
    assert len(evidence) == 2
    assert evidence[_pid(1)].expires_at == previous.expires_at
    assert all(e.advertised_source == "ashby_public_board_latest_publication" and not e.original_publication_verified
               and not e.application_acceptance_verified for e in evidence.values())


@pytest.mark.parametrize("enabled", [False, True])
def test_normal_discovery_opt_in_uses_only_preapproved_board_and_registered_review(tmp_path, monkeypatch, enabled):
    from job_scout.headcountlabs import HeadcountLabsDiscovery
    from job_scout.source_discovery import run_once

    db = tmp_path / "normal.sqlite3"
    repo = create_repository(db)
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = US_BRIEF
    dest = destination(repo, brief.client_id, Sheet("ashby-review-normal"))
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id, destination_id=dest.destination_id, sourcing_plan_id="fixture",
        daily_quota=10, timezone="Africa/Lagos", status="active", delivery_mode="review",
    )
    OperatorClientStore(repo).upsert(
        client_id=brief.client_id, display_name="Fixture", destination_id=dest.destination_id,
        destination_name="Fake Sheet", sourcing_plan_id="fixture", brief=brief,
    )
    profile = delivery_profile_control_id(brief.client_id, dest.destination_id)
    store = DeferredReviewStore(repo, profile_id=profile, key=b"r" * 32)
    board = "0g"  # Existing confirmed target in the production registry, not new admission.
    links = [f"https://jobs.ashbyhq.com/{board}/{_pid(i)}" for i in (1, 2)]
    records = [
        _hcl_record(f"lead-{i}", link, "ashby", source_posting_id=_pid(i))
        for i, link in enumerate(links, 1)
    ]
    calls = []

    def handler(request):
        if request.url.host == "api.headcountlabs.com":
            if request.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            if request.url.path == "/v1/jobs/count":
                assert request.url.params["country"] == "US"
                return httpx.Response(200, json={"count": 2})
            assert request.url.path == "/v1/jobs"
            return httpx.Response(200, json={"data": records, "next_cursor": None})
        assert request.url.host == "api.ashbyhq.com"
        assert request.url.path == "/posting-api/job-board/0g"
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": [_row(1, board=board), _row(2, board=board), _row(3, board=board)]})

    real_client = httpx.Client
    monkeypatch.setattr("job_scout.source_discovery.httpx.Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    report = run_once(
        database=db, base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "report.json", now=NOW, max_health_checks=16, enable_headcountlabs=True,
        enable_ashby_board_review=enabled, deferred_review_stores={brief.client_id: store},
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **__: {}})(),
        headcountlabs_factory=lambda *a, **kw: HeadcountLabsDiscovery(*a, delay_seconds=0, **kw),
    )["headcountlabs"]
    assert len(calls) == (1 if enabled else 0)
    assert report["employer_requests_sent"] == len(calls)
    items = store.read(as_of=NOW)
    assert {str(item.provider_posting_id) for item in items} == {_pid(1), _pid(2)}
    assert all(item.advertised_source == ("ashby_public_board_latest_publication" if enabled
                                           else "headcountlabs_source_posted_at_unverified") for item in items)
    if enabled:
        assert report["ashby_board_review_counts"] == {"ashby_review_employer_review": 2}
    assert report["persisted_jobs"] == report["verified_jobs"] == 0


def test_ashby_same_board_regions_and_form_cap(tmp_path):
    from job_scout.headcountlabs_verify import _europe_rehearsal_brief

    eu = _europe_rehearsal_brief(US_BRIEF, ["DE"])
    data = _hcl_record("euro", f"https://jobs.ashbyhq.com/acme/{_pid(2)}", "ashby",
                       source_posting_id=_pid(2), country="DE")
    eu_lead = extract_headcountlabs_lead(data, region="eu", allowed_countries={"DE"}, brief=eu)
    repo = create_repository(tmp_path / "regions.sqlite3")
    calls = []
    state = AshbyBoardReviewState()

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": [
            _row(1), _row(2, location="Germany", address={"postalAddress": {"addressCountry": "DE"}}),
        ]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        us_result = verify_and_route_leads(
            [_lead(1)], repository=repo, brief=US_BRIEF, now=NOW, client=client,
            max_employer_requests=1, ashby_review_state=state, ashby_review_boards=frozenset({"acme"}),
        )
        eu_result = verify_and_route_leads(
            [eu_lead], repository=repo, brief=eu, now=NOW, client=client,
            max_employer_requests=0, ashby_review_state=state, ashby_review_boards=frozenset({"acme"}),
        )
    assert us_result["ashby_employer_review_count"] == eu_result["ashby_employer_review_count"] == 1
    assert us_result["employer_requests_sent"] == len(calls) == 1
    assert eu_result["employer_requests_sent"] == 0
    assert us_result["selected_for_review"] == eu_result["selected_for_review"] == 0


def test_ashby_exact_board_request_cap_and_response_bounds():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        state = AshbyBoardReviewState()
        for i in range(3):
            assert state.capture(f"board{i}", client, NOW, 5)[1] == 1
        assert state.capture("board3", client, NOW, 5)[0].status == "deferred_request_budget"
    assert len(calls) == 3

    for response, expected in (
        (httpx.Response(200, text='{"jobs":[]}', headers={
            "Content-Type": "application/json", "Content-Length": "4194305",
        }), "deferred_body_cap"),
        (httpx.Response(200, text='{"jobs":[],"jobs":[]}', headers={
            "Content-Type": "application/json",
        }), "malformed_response"),
        (httpx.Response(302, headers={"Location": "https://example.org"}), "provider_error"),
    ):
        with httpx.Client(transport=httpx.MockTransport(lambda _, r=response: r), follow_redirects=True) as client:
            capture, requests = AshbyBoardReviewState().capture("acme", client, NOW, 1)
        assert capture.status == expected and requests == 1


def test_dual_rehearsal_opt_in_ashby_and_forms_share_one_cap(tmp_path):
    from job_scout.headcountlabs_verify import run_live_job_level_check

    calls = []

    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 2})
        assert request.url.path == "/v1/jobs" and request.url.params["limit"] == "2"
        us = request.url.params["country"] == "US"
        country, n = ("US", 1) if us else ("DE", 2)
        identifier = str(744000151000 + n)
        link = f"https://jobs.smartrecruiters.com/Example{n}/{identifier}-engineer"
        return httpx.Response(200, json={"data": [
            _hcl_record(f"ashby-{n}", f"https://jobs.ashbyhq.com/acme/{_pid(n)}", "ashby",
                        source_posting_id=_pid(n), country=country),
            _hcl_record(f"sr-{n}", link, "smartrecruiters", country=country),
        ], "next_cursor": None})

    def ats(request):
        calls.append(str(request.url))
        assert len(calls) <= 6
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [
                _row(1), _row(2, location="Germany", address={"postalAddress": {"addressCountry": "DE"}}),
            ]})
        if request.url.host == "api.smartrecruiters.com":
            posting = request.url.path.rsplit("/", 1)[-1]
            n = int(posting[-1])
            link = f"https://jobs.smartrecruiters.com/Example{n}/{posting}-engineer"
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(),
                "postingUrl": link, "applyUrl": link + "/apply",
                "company": {"identifier": f"Example{n}", "name": f"Example {n}"},
                "location": {"country": "us" if n == 1 else "de", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote backend software engineering."}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume">'
                                        '<button type="submit">Submit</button></form>',
                              headers={"Content-Type": "text/html"})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as hc,
        httpx.Client(transport=httpx.MockTransport(ats)) as ac,
    ):
        result = run_live_job_level_check(
            api_key="fixture-key", now=NOW, hcl_client=hc, ats_client=ac,
            max_records=4, max_employer_requests=6, europe_rehearsal_countries=["DE"],
            check_application_forms=True, ashby_review_boards=["acme"], output=tmp_path / "dual.json",
        )
    assert result["status"] == "success"
    assert result["employer_requests_sent"] == len(calls) == 5
    assert sum("api.ashbyhq.com" in url for url in calls) == 1
    for region in ("us", "eu"):
        observation = result["regions"][region]
        assert observation["ashby_employer_review_count"] == 1
        assert observation["eligible_review_count"] == 1  # SmartRecruiters only
        assert observation["application_proofs"] == {"visible_application_controls": 1}
