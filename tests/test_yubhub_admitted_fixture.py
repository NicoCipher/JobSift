"""YubHub v2 shared quota -> shared admitted-core writer parity tests (JOB-5)."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief, _us_brief
from test_headcountlabs_verify import _hcl_record
from test_shared_quota_v2_fixture import EGRESS, NOW, _seed_fixture

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_verified_leads,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.pegel_admitted_fixture import collect_admitted_pegel_fixture_page
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.yubhub_admitted_fixture import collect_admitted_yubhub_fixture_page
from job_scout.yubhub_fixture_session import (
    TrustedYubHubFixtureEvidence,
    YubHubFixturePage,
    YubHubFixtureSession,
)

US_URL = "https://job-boards.greenhouse.io/fixture-us/jobs/101"
US_URL_2 = "https://job-boards.greenhouse.io/fixture-us/jobs/102"
EU_URL = "https://job-boards.greenhouse.io/fixture-eu/jobs/201"
UNADMITTED_URL = "https://job-boards.greenhouse.io/unadmitted-co/jobs/303"


def _admit(store, urls):
    for url in urls:
        candidate = candidate_from_url(url)
        assert candidate is not None
        store.observe_candidate(
            **candidate,
            discovery_source="fixture-reviewed",
            crawl_id="synthetic",
            query_id="fixture",
            captured_at="20261225084300",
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
                "current_postings": 2,
                "inventory_exact": True,
                "error": None,
            },
        )
    return {t.target_identity: t.company_hint for t in store.admitted_targets(now=NOW)}


def _gh_response(board: str, ident: int, loc: str, *, fresh: bool = True) -> httpx.Response:
    ts = (NOW - timedelta(hours=6 if fresh else 100)).isoformat()
    return httpx.Response(
        200,
        json={
            "id": ident,
            "title": "Software Engineer",
            "location": {"name": loc},
            "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{ident}",
            "content": "<p>Remote engineering role. Build backend software APIs.</p>",
            "first_published": ts,
        },
    )


def test_yubhub_admitted_route_shares_v2_quota_dedupe_and_delivery(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime as _dt

    from job_scout.storage import daily_batches

    class _Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", _Clock)
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=6, requests=5)
    approved = _admit(store, (US_URL, EU_URL))
    repo = store.repository
    us_brief = _us_brief()
    eu_brief = _eu_brief()
    shared_state = DirectVerificationRunState()
    employer_calls: list[str] = []

    def employer_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        employer_calls.append(path)
        if path.endswith("/fixture-us/jobs/101"):
            return _gh_response("fixture-us", 101, "Remote, United States")
        if path.endswith("/fixture-us/jobs/102"):
            assert guard.diagnostics()["yub_pending"] == 0
            return _gh_response("fixture-us", 102, "Remote, United States")
        if path.endswith("/fixture-eu/jobs/201"):
            return _gh_response("fixture-eu", 201, "Remote, Germany")
        return httpx.Response(404)

    # 1. Headcount Labs verifies fixture-us/101 (already cached in shared_state).
    hcl_lead = extract_headcountlabs_lead(
        _hcl_record("synthetic-hcl", US_URL, "greenhouse", country="US"),
        region="us",
        allowed_countries={"US"},
        brief=us_brief,
    )
    with httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as emp_client:
        hcl_res = persist_admitted_verified_leads(
            [hcl_lead],
            repository=repo,
            brief=us_brief,
            now=NOW,
            client=emp_client,
            approved_companies=approved,
            direct_verification_state=shared_state,
            core_remaining_requests=4,
        )
    assert hcl_res["persisted_jobs"] == 1

    # 2. YubHub returns duplicate 101, fresh 102, and unadmitted 303.
    yub_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    yub = ProposedSource.YUBHUB
    yub_session = YubHubFixtureSession(
        guard,
        TrustedYubHubFixtureEvidence(
            yub,
            EGRESS[yub],
            1,
            (YubHubFixturePage("us", "/search", tuple(yub_query.items())),),
        ),
    )

    def yub_index(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.yubhub.co" and request.url.path == "/search"
        assert guard.diagnostics()["yub_pending"] == 3
        rows = [
            {
                "id": "yh-dup",
                "title": "Software Engineer",
                "company": "Fixture",
                "location": "Remote, United States",
                "work_arrangement": "remote",
                "source_url": US_URL,
                "enriched_at": int(NOW.timestamp() * 1000),
            },
            {
                "id": "yh-new",
                "title": "Software Engineer",
                "company": "Fixture",
                "location": "Remote, United States",
                "work_arrangement": "remote",
                "source_url": US_URL_2,
                "enriched_at": int(NOW.timestamp() * 1000),
            },
            {
                "id": "yh-unadmitted",
                "title": "Software Engineer",
                "company": "Other",
                "location": "Remote, United States",
                "work_arrangement": "remote",
                "source_url": UNADMITTED_URL,
                "enriched_at": int(NOW.timestamp() * 1000),
            },
        ]
        return httpx.Response(200, json={"data": {"jobs": rows}})

    with (
        httpx.Client(transport=httpx.MockTransport(yub_index), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        yh_res = collect_admitted_yubhub_fixture_page(
            repository=repo,
            brief=us_brief,
            now=NOW,
            index_client=i_client,
            employer_client=e_client,
            session=yub_session,
            approved_companies=approved,
            direct_verification_state=shared_state,
            max_records=3,
            remaining_requests=3,
            search_query=yub_query,
            enabled=True,
        )
    assert yh_res["status"] == "fixture_routed"
    assert yh_res["persisted_jobs"] == 1
    assert employer_calls.count("/v1/boards/fixture-us/jobs/101") == 1
    assert employer_calls.count("/v1/boards/fixture-us/jobs/102") == 1
    assert not any("unadmitted-co" in p for p in employer_calls)

    # 3. Pegel verifies fixture-eu/201 using the exact same v2 quota + shared_state.
    pegel = ProposedSource.PEGEL
    pegel_session = PegelFixtureSession(
        guard,
        TrustedPegelFixtureEvidence(
            pegel.value,
            EGRESS[pegel],
            guard.authority.scope,
            NOW,
            guard.authority.floor,
            2,
            ("berlin",),
        ),
    )

    def pegel_index(_request: httpx.Request) -> httpx.Response:
        rows = [
            {
                "id": "pg-eu",
                "title": "Software Engineer",
                "company": {"name": "EuroFixture"},
                "status": "active",
                "remoteModeTier": "remote-only",
                "atsUrl": EU_URL,
                "pegelUrl": "https://pegel.berlin/jobs/pg-eu",
            }
        ]
        return httpx.Response(
            200,
            json={
                "data": rows,
                "publicationEligibilityVersion": 1,
                "pagination": {"page": 1, "pageSize": 1, "totalCount": 1, "totalPages": 1},
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(pegel_index), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        pg_res = collect_admitted_pegel_fixture_page(
            repository=repo,
            brief=eu_brief,
            now=NOW,
            index_client=i_client,
            employer_client=e_client,
            session=pegel_session,
            approved_companies=approved,
            direct_verification_state=shared_state,
            max_records=1,
            remaining_requests=2,
            enabled=True,
        )
    assert pg_res["status"] == "fixture_routed"
    assert pg_res["persisted_jobs"] == 1

    # Distinct counters across all 3 sources — zero aliasing!
    diag = guard.diagnostics()
    assert (diag["yub_confirmed"], diag["pegel_confirmed"]) == (3, 1)
    assert diag["yub_pending"] == 0 and diag["pegel_pending"] == 0

    # Provenance keeps YubHub credit separate from employer facts.
    with repo.connect() as conn:
        rows = conn.execute("SELECT payload_json FROM jobs").fetchall()
    metas = [json.loads(r["payload_json"]).get("raw_metadata", {}) for r in rows]
    yh_meta = [m["free_index_discovery"] for m in metas if m.get("free_index_discovery", {}).get("index_source") == "yubhub"]
    assert len(yh_meta) == 1
    assert yh_meta[0]["attribution"] == "Data by YubHub"
    assert yh_meta[0]["authoritative_publication_date"] is False

    # Disposable US delivery batch lands both US jobs once; replay adds zero duplicates.
    _, ids = evaluate_recent_inventory(repository=repo, brief=us_brief, retention_hours=72, evaluated_at=NOW)
    assert len(ids) == 2
    dest = str(tmp_path / "us-delivery.csv")
    batch_store = DailyBatchStore(repo)
    b1 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=us_brief.client_id,
            destination=dest,
            idempotency_key="yh-b1",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=NOW,
            evidence_scope_id="yh-b1",
            evaluation_id="yh-b1",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(us_brief.client_id, ids),
        ),
    )
    assert len(b1.items) == 2
    frozen_rows = batch_store.export_rows(b1.batch_id)
    assert sum(row["Job Description"].endswith("Data by YubHub (https://yubhub.co)") for row in frozen_rows) == 1
    assert all("YubHub" not in row["Job Platform"] for row in frozen_rows)
    finalize_daily_batch(repository=repo, batch_id=b1.batch_id)
    assert batch_store.export_rows(b1.batch_id) == frozen_rows
    b2 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=us_brief.client_id,
            destination=dest,
            idempotency_key="yh-b2",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=NOW,
            evidence_scope_id="yh-b2",
            evaluation_id="yh-b2",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(us_brief.client_id, ids),
        ),
    )
    assert not b2.items


def test_yubhub_admitted_route_holds_429_and_unknown_without_employer_calls(tmp_path) -> None:
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=4, requests=3)
    approved = _admit(store, (US_URL,))
    yub = ProposedSource.YUBHUB
    query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    session = YubHubFixtureSession(
        guard,
        TrustedYubHubFixtureEvidence(yub, EGRESS[yub], 1, (YubHubFixturePage("us", "/search", tuple(query.items())),)),
    )
    employer_calls: list[str] = []

    def rate_limited(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "600"})

    def employer(request: httpx.Request) -> httpx.Response:
        employer_calls.append(str(request.url))
        return _gh_response("fixture-us", 101, "Remote, United States")

    with (
        httpx.Client(transport=httpx.MockTransport(rate_limited), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as e_client,
    ):
        res = collect_admitted_yubhub_fixture_page(
            repository=store.repository,
            brief=_us_brief(),
            now=NOW,
            index_client=i_client,
            employer_client=e_client,
            session=session,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=2,
            remaining_requests=2,
            search_query=query,
            enabled=True,
        )
    assert res["status"] == "source_held"
    assert res["employer_requests_sent"] == 0
    assert employer_calls == []
    assert guard.diagnostics()["yub_pending"] == 2
