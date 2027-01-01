"""Operational tests for shared-slot YubHub + multi-market Pegel runner (JOB-5)."""

from __future__ import annotations

import json
from datetime import datetime as _dt
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief, _us_brief
from test_shared_quota_v2_fixture import EGRESS, NOW, _seed_fixture

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import (
    PostingFreshnessRule,
    RemoteStatus,
    RuleIntent,
    SearchBrief,
    TargetMarketRule,
    UnknownEligibilityPolicy,
    WorkModeRule,
)
from job_scout.europe_brief_policy import EUROPE_CLIENT_ID
from job_scout.headcountlabs_verify import DirectVerificationRunState
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.pegel_admitted_fixture import collect_admitted_pegel_fixture_page
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.yubhub_fixture_session import YubHubFixturePage
from job_scout.yubhub_pegel_slot_runner import (
    PegelSlotStep,
    YubHubSlotStep,
    run_yubhub_pegel_shared_slot,
)

US_URL = "https://job-boards.greenhouse.io/fixture-us/jobs/101"
EU_DE_URL = "https://job-boards.greenhouse.io/fixture-eu/jobs/201"
EU_DE_URL_2 = "https://job-boards.greenhouse.io/fixture-eu/jobs/202"
EU_FR_URL = "https://job-boards.greenhouse.io/fixture-fr/jobs/301"


def _pin_clock(monkeypatch: pytest.MonkeyPatch, target_now) -> None:
    from job_scout.storage import daily_batches

    class _Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return target_now.replace(tzinfo=None) if tz is None else target_now.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", _Clock)


def _admit(store, urls) -> dict[str, str]:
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


def _gh_response(board: str, ident: int, loc: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": ident,
            "title": "Software Engineer",
            "location": {"name": loc},
            "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{ident}",
            "content": "<p>Remote engineering role. Build backend software APIs.</p>",
            "first_published": (NOW - timedelta(hours=5)).isoformat(),
        },
    )


def _country_eu_brief(country: str) -> SearchBrief:
    return SearchBrief(
        client_id=EUROPE_CLIENT_ID,
        brief_version="operator-style-sourcing-brief-v1",
        target_roles=("Backend Engineer", "Software Engineer"),
        preferred_terms=("engineering",),
        target_market=TargetMarketRule(
            intent=RuleIntent.MUST,
            countries=(country,),
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        work_mode=WorkModeRule(
            intent=RuleIntent.MUST,
            modes={RemoteStatus.REMOTE},
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        management_roles=RuleIntent.AVOID,
        posting_freshness=PostingFreshnessRule(max_age_hours=72),
    )


def test_shared_slot_yubhub_and_multimarket_pegel_quota_dedupe_and_delivery(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, NOW)
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=10, requests=10)
    approved = _admit(store, (US_URL, EU_DE_URL, EU_FR_URL))
    repo = store.repository
    us_brief = _us_brief()
    eu_brief = _eu_brief()
    shared_state = DirectVerificationRunState()
    employer_calls: list[str] = []

    us_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    eu_query = {"q": "software engineer", "arrangement": "remote"}

    def yubhub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("country") == "US":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "jobs": [
                            {
                                "id": "yh-us-101",
                                "title": "Software Engineer",
                                "company": "Fixture US",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": US_URL,
                                "enriched_at": int(NOW.timestamp() * 1000),
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "jobs": [
                        {
                            "id": "yh-eu-201",
                            "title": "Software Engineer",
                            "company": "Fixture EU",
                            "location": "Remote, Germany",
                            "work_arrangement": "remote",
                            "source_url": EU_DE_URL,
                            "enriched_at": int(NOW.timestamp() * 1000),
                        }
                    ]
                }
            },
        )

    def pegel_handler(request: httpx.Request) -> httpx.Response:
        market = request.url.params["market"]
        if market == "berlin":
            rows = [
                {
                    "id": "pg-de-dup",
                    "title": "Software Engineer",
                    "company": {"name": "Fixture EU"},
                    "status": "active",
                    "remoteModeTier": "remote-only",
                    "atsUrl": EU_DE_URL,  # duplicate of YubHub EU lead
                    "pegelUrl": "https://pegel.berlin/jobs/pg-de-dup",
                },
                {
                    "id": "pg-de-202",
                    "title": "Software Engineer",
                    "company": {"name": "Fixture EU"},
                    "status": "active",
                    "remoteModeTier": "remote-only",
                    "atsUrl": EU_DE_URL_2,
                    "pegelUrl": "https://pegel.berlin/jobs/pg-de-202",
                },
            ]
        else:
            assert market == "paris"
            rows = [
                {
                    "id": "pg-fr-301",
                    "title": "Software Engineer",
                    "company": {"name": "Fixture FR"},
                    "status": "active",
                    "remoteModeTier": "remote-only",
                    "atsUrl": EU_FR_URL,
                    "pegelUrl": "https://pegel.berlin/jobs/pg-fr-301",
                }
            ]
        page_size = int(request.url.params["pageSize"])
        return httpx.Response(
            200,
            json={
                "data": rows,
                "publicationEligibilityVersion": 1,
                "pagination": {"page": 1, "pageSize": page_size, "totalCount": len(rows), "totalPages": 1},
            },
        )

    def employer_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        employer_calls.append(path)
        if path.endswith("/fixture-us/jobs/101"):
            return _gh_response("fixture-us", 101, "Remote, United States")
        if path.endswith("/fixture-eu/jobs/201"):
            return _gh_response("fixture-eu", 201, "Remote, Germany")
        if path.endswith("/fixture-eu/jobs/202"):
            return _gh_response("fixture-eu", 202, "Remote, Germany")
        if path.endswith("/fixture-fr/jobs/301"):
            return _gh_response("fixture-fr", 301, "Remote, France")
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(yubhub_handler), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(pegel_handler), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        result = run_yubhub_pegel_shared_slot(
            repository=repo,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=shared_state,
            initial_ordinal=1,
            total_employer_request_cap=4,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=(
                YubHubSlotStep(us_brief, YubHubFixturePage("us", "/search", tuple(us_query.items())), 2, search_query=us_query),
                YubHubSlotStep(eu_brief, YubHubFixturePage("europe", "/search", tuple(eu_query.items())), 2, search_query=eu_query),
            ),
            pegel_steps=(
                PegelSlotStep(eu_brief, "berlin", 2),
                PegelSlotStep(eu_brief, "paris", 2),
            ),
            enabled=True,
        )

    assert result["status"] == "slot_completed"
    assert result["next_ordinal"] == 5  # 4 sequential reservations (1..4)
    assert result["employer_requests_sent"] == 4
    assert result["remaining_employer_requests"] == 0
    # Cross-source duplicate EU_DE_URL fetched exactly once!
    assert employer_calls.count("/v1/boards/fixture-eu/jobs/201") == 1
    assert sorted(employer_calls) == [
        "/v1/boards/fixture-eu/jobs/201",
        "/v1/boards/fixture-eu/jobs/202",
        "/v1/boards/fixture-fr/jobs/301",
        "/v1/boards/fixture-us/jobs/101",
    ]
    # JEH remains explicitly held.
    assert result["jobseveryhour"]["status"] == "held_pending_shared_ledger_admission"
    assert result["jobseveryhour"]["index_requests"] == 0
    assert result["jobseveryhour"]["persisted_jobs"] == 0
    # Distinct v2 quota counters — zero aliasing.
    diag = result["quota_diagnostics"]
    assert diag["yub_confirmed"] == 2
    assert diag["pegel_confirmed"] == 3
    assert diag["yub_pending"] == 0 and diag["pegel_pending"] == 0
    assert diag["admission_authority"] is False

    # Attribution preserved separately per source.
    with repo.connect() as conn:
        rows = conn.execute("SELECT source_job_id, payload_json FROM jobs").fetchall()
    by_id = {r["source_job_id"]: json.loads(r["payload_json"])["raw_metadata"]["free_index_discovery"] for r in rows}
    assert by_id["101"]["attribution"] == "Data by YubHub"
    assert by_id["201"]["attribution"] == "Data by YubHub"
    assert by_id["202"]["attribution"] == "Source: Pegel"
    assert by_id["202"]["attribution_url"] == "https://pegel.berlin/jobs/pg-de-202"
    assert by_id["301"]["attribution"] == "Source: Pegel"
    assert by_id["301"]["attribution_url"] == "https://pegel.berlin/jobs/pg-fr-301"
    assert all(m["authoritative_publication_date"] is False for m in by_id.values())

    # Disposable US & EU delivery batches deliver once; replay adds zero duplicates.
    batch_store = DailyBatchStore(repo)
    for label, brief, expected_count in (("us", us_brief, 1), ("eu", eu_brief, 3)):
        _, ids = evaluate_recent_inventory(repository=repo, brief=brief, retention_hours=72, evaluated_at=NOW)
        assert len(ids) == expected_count
        dest = str(tmp_path / f"{label}.csv")
        b1 = prepare_daily_batch(
            repository=repo,
            request=DailyBatchRequest(
                client_id=brief.client_id,
                destination=dest,
                idempotency_key=f"slot-{label}-1",
                requested_quota=10,
                include_needs_review=False,
                max_jobs_per_employer_per_batch=3,
                max_posting_age_hours=72,
                unknown_posting_age_policy="reject",
                freshness_evaluated_at=NOW,
                evidence_scope_id=f"slot-{label}-1",
                evaluation_id=f"slot-{label}-1",
                candidate_job_ids=ids,
                evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
            ),
        )
        assert len(b1.items) == expected_count
        finalize_daily_batch(repository=repo, batch_id=b1.batch_id)
        b2 = prepare_daily_batch(
            repository=repo,
            request=DailyBatchRequest(
                client_id=brief.client_id,
                destination=dest,
                idempotency_key=f"slot-{label}-2",
                requested_quota=10,
                include_needs_review=False,
                max_jobs_per_employer_per_batch=3,
                max_posting_age_hours=72,
                unknown_posting_age_policy="reject",
                freshness_evaluated_at=NOW,
                evidence_scope_id=f"slot-{label}-2",
                evaluation_id=f"slot-{label}-2",
                candidate_job_ids=ids,
                evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
            ),
        )
        assert not b2.items


def test_shared_slot_yubhub_429_isolates_failure_and_pegel_proceeds(tmp_path) -> None:
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=6, requests=5)
    approved = _admit(store, (US_URL, EU_DE_URL))
    us_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    employer_calls: list[str] = []

    def yubhub_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "600"})

    def pegel_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "pg-de-201",
                        "title": "Software Engineer",
                        "company": {"name": "Fixture EU"},
                        "status": "active",
                        "remoteModeTier": "remote-only",
                        "atsUrl": EU_DE_URL,
                        "pegelUrl": "https://pegel.berlin/jobs/pg-de-201",
                    }
                ],
                "publicationEligibilityVersion": 1,
                "pagination": {"page": 1, "pageSize": int(request.url.params["pageSize"]), "totalCount": 1, "totalPages": 1},
            },
        )

    def employer(request: httpx.Request) -> httpx.Response:
        employer_calls.append(request.url.path)
        return _gh_response("fixture-eu", 201, "Remote, Germany")

    with (
        httpx.Client(transport=httpx.MockTransport(yubhub_429), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(pegel_ok), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as e_client,
    ):
        res = run_yubhub_pegel_shared_slot(
            repository=store.repository,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            initial_ordinal=1,
            total_employer_request_cap=3,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=(YubHubSlotStep(_us_brief(), YubHubFixturePage("us", "/search", tuple(us_query.items())), 2, search_query=us_query),),
            pegel_steps=(PegelSlotStep(_eu_brief(), "berlin", 2),),
            enabled=True,
        )

    assert res["status"] == "slot_partial_held"
    assert res["yubhub"]["held_steps"] == 1
    assert res["yubhub"]["persisted_jobs"] == 0
    assert res["pegel"]["persisted_jobs"] == 1
    assert res["jobseveryhour"]["status"] == "held_pending_shared_ledger_admission"
    assert employer_calls == ["/v1/boards/fixture-eu/jobs/201"]
    diag = res["quota_diagnostics"]
    assert diag["yub_pending"] == 2
    assert diag["pegel_confirmed"] == 1
    assert store.get_cursor(discovery_source="free-index:yubhub", query_id="__cooldown__") is not None


def test_shared_slot_yubhub_overrun_halts_ledger_and_stops_pegel(tmp_path) -> None:
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=6, requests=5)
    approved = _admit(store, (US_URL, EU_DE_URL))
    us_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    pegel_calls: list[str] = []
    employer_calls: list[str] = []

    def yubhub_overrun(_request: httpx.Request) -> httpx.Response:
        # max_records=1 but returns 2 rows -> confirmed overrun halts shared ledger.
        return httpx.Response(200, json={"data": {"jobs": [{"id": "1"}, {"id": "2"}]}})

    with (
        httpx.Client(transport=httpx.MockTransport(yubhub_overrun), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(lambda r: (pegel_calls.append(str(r.url)) or httpx.Response(200))), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(lambda r: (employer_calls.append(str(r.url)) or httpx.Response(200))), trust_env=False) as e_client,
    ):
        res = run_yubhub_pegel_shared_slot(
            repository=store.repository,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            initial_ordinal=1,
            total_employer_request_cap=3,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=(YubHubSlotStep(_us_brief(), YubHubFixturePage("us", "/search", tuple(us_query.items())), 1, search_query=us_query),),
            pegel_steps=(PegelSlotStep(_eu_brief(), "berlin", 1),),
            enabled=True,
        )

    assert res["status"] == "ledger_halted"
    assert res["quota_diagnostics"]["halted"] is True
    assert pegel_calls == []
    assert employer_calls == []
    assert res["pegel"]["index_requests"] == 0
    assert res["yubhub"]["persisted_jobs"] == 0


@pytest.mark.parametrize("market,country", [("paris", "Germany"), ("berlin", "France"), ("unknown-city", "Germany")])
def test_pegel_market_country_mismatch_holds_without_requests(tmp_path, market: str, country: str) -> None:
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=4, requests=3)
    approved = _admit(store, (EU_DE_URL,))
    session = PegelFixtureSession(
        guard,
        TrustedPegelFixtureEvidence(
            ProposedSource.PEGEL.value,
            EGRESS[ProposedSource.PEGEL],
            guard.authority.scope,
            NOW,
            guard.authority.floor,
            1,
            ("berlin", "paris"),
        ),
    )
    index_calls: list[str] = []
    with (
        httpx.Client(transport=httpx.MockTransport(lambda r: (index_calls.append(str(r.url)) or httpx.Response(200))), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(lambda _r: pytest.fail("employer GET")), trust_env=False) as e_client,
    ):
        res = collect_admitted_pegel_fixture_page(
            repository=store.repository,
            brief=_country_eu_brief(country),
            now=NOW,
            index_client=i_client,
            employer_client=e_client,
            session=session,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=1,
            remaining_requests=1,
            market=market,
            enabled=True,
        )
    assert res["status"] == "authority_held"
    assert res["index_requests"] == 0
    assert res["employer_requests_sent"] == 0
    assert index_calls == []


@pytest.mark.parametrize(
    "case",
    [
        "dup_pegel_market",
        "invalid_pegel_market",
        "pegel_country_mismatch",
        "dup_yubhub_page_reordered_query",
        "yubhub_query_page_mismatch",
        "yubhub_region_mismatch",
        "yubhub_bad_max_records",
    ],
)
def test_shared_slot_rejects_invalid_or_duplicate_plan_before_any_request(tmp_path, case: str) -> None:
    """Any invalid or duplicate YubHub/Pegel step must leave ledger and jobs untouched with JEH held."""
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=6, requests=6)
    approved = _admit(store, (US_URL, EU_DE_URL))
    repo = store.repository
    us_brief = _us_brief()
    eu_brief = _eu_brief()
    de_only = _country_eu_brief("Germany")
    us_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    us_page = YubHubFixturePage("us", "/search", tuple(us_query.items()))
    us_page_reordered = YubHubFixturePage("us", "/search", tuple(reversed(tuple(us_query.items()))))
    valid_yh = (YubHubSlotStep(us_brief, us_page, 1, search_query=us_query),)
    valid_pg = (PegelSlotStep(eu_brief, "berlin", 1),)

    if case == "dup_pegel_market":
        yubhub_steps, pegel_steps = valid_yh, (PegelSlotStep(eu_brief, "berlin", 1), PegelSlotStep(eu_brief, "berlin", 1))
    elif case == "invalid_pegel_market":
        yubhub_steps, pegel_steps = valid_yh, (PegelSlotStep(eu_brief, "not-a-market", 1),)
    elif case == "pegel_country_mismatch":
        yubhub_steps, pegel_steps = valid_yh, (PegelSlotStep(de_only, "paris", 1),)
    elif case == "dup_yubhub_page_reordered_query":
        yubhub_steps = (
            YubHubSlotStep(us_brief, us_page, 1, search_query=us_query),
            YubHubSlotStep(us_brief, us_page_reordered, 1, search_query=dict(us_page_reordered.query)),
        )
        pegel_steps = valid_pg
    elif case == "yubhub_query_page_mismatch":
        yubhub_steps = (
            YubHubSlotStep(
                us_brief,
                us_page,
                1,
                search_query={"q": "backend engineer", "country": "US", "arrangement": "remote"},
            ),
        )
        pegel_steps = valid_pg
    elif case == "yubhub_region_mismatch":
        yubhub_steps = (YubHubSlotStep(eu_brief, us_page, 1, search_query=us_query),)
        pegel_steps = valid_pg
    else:
        assert case == "yubhub_bad_max_records"
        yubhub_steps = (YubHubSlotStep(us_brief, us_page, 99, search_query=us_query),)
        pegel_steps = valid_pg

    ledger_before = guard.diagnostics()
    with repo.connect() as conn:
        jobs_before = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    calls: list[str] = []

    def fail_on_call(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise AssertionError(f"unexpected request: {request.url}")

    with (
        httpx.Client(transport=httpx.MockTransport(fail_on_call), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(fail_on_call), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(fail_on_call), trust_env=False) as e_client,
    ):
        res = run_yubhub_pegel_shared_slot(
            repository=repo,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            initial_ordinal=1,
            total_employer_request_cap=3,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=yubhub_steps,
            pegel_steps=pegel_steps,
            enabled=True,
        )

    assert res["status"] == "authority_held"
    assert res["next_ordinal"] == 1
    assert res["employer_requests_sent"] == 0
    assert res["yubhub"]["index_requests"] == 0
    assert res["pegel"]["index_requests"] == 0
    assert res["jobseveryhour"]["status"] == "held_pending_shared_ledger_admission"
    assert res["jobseveryhour"]["index_requests"] == 0
    assert calls == []
    assert guard.diagnostics() == ledger_before
    with repo.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == jobs_before


def test_shared_slot_avoids_back_to_back_diagnostics_reads(tmp_path) -> None:
    guard, store, _, _, _ = _seed_fixture(tmp_path, records=10, requests=10)
    approved = _admit(store, (US_URL, EU_DE_URL))
    repo = store.repository
    us_brief = _us_brief()
    eu_brief = _eu_brief()
    us_query = {"q": "software engineer", "country": "US", "arrangement": "remote"}
    us_page = YubHubFixturePage("us", "/search", tuple(us_query.items()))

    diag_calls = 0
    orig_diagnostics = guard.diagnostics

    def counting_diagnostics():
        nonlocal diag_calls
        diag_calls += 1
        return orig_diagnostics()

    guard.diagnostics = counting_diagnostics

    def yh_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"})

    def pg_berlin(request: httpx.Request) -> httpx.Response:
        page_size = int(request.url.params["pageSize"])
        rows = [
            {
                "id": "pg-de-201",
                "title": "Software Engineer",
                "company": {"name": "Fixture EU"},
                "status": "active",
                "remoteModeTier": "remote-only",
                "atsUrl": EU_DE_URL,
                "pegelUrl": "https://pegel.berlin/jobs/pg-de-201",
            }
        ]
        return httpx.Response(
            200,
            json={
                "data": rows,
                "publicationEligibilityVersion": 1,
                "pagination": {"page": 1, "pageSize": page_size, "totalCount": 1, "totalPages": 1},
            },
        )

    def emp(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/fixture-eu/jobs/201"):
            return _gh_response("fixture-eu", 201, "Remote, Germany")
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(yh_429), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(pg_berlin), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(emp), trust_env=False) as e_client,
    ):
        res = run_yubhub_pegel_shared_slot(
            repository=repo,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            initial_ordinal=1,
            total_employer_request_cap=2,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=(YubHubSlotStep(us_brief, us_page, 1, search_query=us_query),),
            pegel_steps=(PegelSlotStep(eu_brief, "berlin", 1),),
            enabled=True,
        )

    assert res["status"] == "slot_partial_held"
    assert res["yubhub"]["held_steps"] == 1
    assert res["pegel"]["persisted_jobs"] == 1
    # Initial check, post-YubHub-hold check (reused before Pegel), final post-Pegel check.
    assert diag_calls == 3

    # Halted ledger at slot start reads diagnostics exactly once and returns immediately.
    with repo.connect() as conn:
        row = conn.execute(
            "SELECT crawl_id FROM source_discovery_cursors "
            "WHERE discovery_source='shared-index-quota-v1' AND query_id='__state__'"
        ).fetchone()
        state = json.loads(row["crawl_id"])
        state["halted"] = True
        conn.execute(
            "UPDATE source_discovery_cursors SET crawl_id=? "
            "WHERE discovery_source='shared-index-quota-v1' AND query_id='__state__'",
            (json.dumps(state, sort_keys=True, separators=(",", ":")),),
        )
    diag_calls = 0
    with (
        httpx.Client(transport=httpx.MockTransport(yh_429), trust_env=False) as yh_client,
        httpx.Client(transport=httpx.MockTransport(pg_berlin), trust_env=False) as pg_client,
        httpx.Client(transport=httpx.MockTransport(emp), trust_env=False) as e_client,
    ):
        halted = run_yubhub_pegel_shared_slot(
            repository=repo,
            guard=guard,
            now=NOW,
            yubhub_index_client=yh_client,
            pegel_index_client=pg_client,
            employer_client=e_client,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            initial_ordinal=3,
            total_employer_request_cap=2,
            yubhub_egress_sha256=EGRESS[ProposedSource.YUBHUB],
            pegel_egress_sha256=EGRESS[ProposedSource.PEGEL],
            yubhub_steps=(YubHubSlotStep(us_brief, us_page, 1, search_query=us_query),),
            pegel_steps=(PegelSlotStep(eu_brief, "berlin", 1),),
            enabled=True,
        )
    assert halted["status"] == "ledger_halted"
    assert halted["quota_diagnostics"]["halted"] is True
    assert diag_calls == 1


