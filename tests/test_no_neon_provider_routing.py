"""End-to-end routing and combined discovery tests for all 12 agreed ATS providers."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.domain.models import SourceTarget
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.board_plan import ALL_PROVIDERS, PROVIDERS, plan_boards
from validation.no_neon_discovery.employer_intake import EmployerPage, inspect_employer_page
from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS, collect_europe_review
from validation.no_neon_discovery.known_board_review import (
    known_catalog,
    run_combined_review,
    run_known_review,
)
from validation.no_neon_discovery.provider_routing import (
    ALL_PROVIDERS as ROUTED_ALL,
)
from validation.no_neon_discovery.provider_routing import (
    EXCLUDED_PROVIDERS,
    REVIEW_DISCOVERY_QUERIES,
    parse_review_board_url,
)
from validation.no_neon_discovery.review_links import (
    build_review_snapshot,
    open_review_snapshot,
    seal_review_snapshot,
)
from validation.no_neon_discovery.search import BRIEF, DEFAULT_REGISTRY, review_board_urls
from validation.no_neon_discovery.source_routes import ALL_CAP, existing_readers
from validation.no_neon_discovery.two_way import BoardWave, SearchedLeads, source_two_ways

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
BRIEF_VALUE = load_search_brief(BRIEF)
TEST_KEY = base64.urlsafe_b64encode(b"z" * 32).rstrip(b"=").decode("ascii")

SAMPLE_URLS = {
    "greenhouse": "https://job-boards.greenhouse.io/example-gh/jobs/12345",
    "ashby": "https://jobs.ashbyhq.com/example-ashby/11111111-1111-4111-8111-111111111111",
    "lever": "https://jobs.lever.co/example-lever/22222222-2222-4222-8222-222222222222",
    "smartrecruiters": "https://jobs.smartrecruiters.com/ExampleSR/744000012345-software-engineer",
    "workday": "https://examplewd.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Software-Engineer_R100",
    "workable": "https://apply.workable.com/acme-co/j/ABCD1234",
    "personio": "https://acme.jobs.personio.de/job/2919628",
    "teamtailor": "https://acme.teamtailor.com/jobs/8909399-software-engineer",
    "recruitee": "https://acme.recruitee.com/o/software-engineer",
    "pinpoint": "https://acme.pinpointhq.com/en/postings/33333333-3333-4333-8333-333333333333",
    "breezy": "https://acme.breezy.hr/p/abcdef123456-software-engineer",
    "gem": "https://jobs.gem.com/acme/post-42",
}


def test_all_twelve_providers_route_and_excluded_providers_are_rejected():
    assert set(SAMPLE_URLS) == ALL_PROVIDERS == ROUTED_ALL
    assert len(ALL_PROVIDERS) == 12
    assert len(PROVIDERS) == 10
    assert EXCLUDED_PROVIDERS == {"rippling", "bamboohr"}
    assert not (ALL_PROVIDERS & EXCLUDED_PROVIDERS)
    assert len(REVIEW_DISCOVERY_QUERIES) >= 12

    for provider, url in SAMPLE_URLS.items():
        parsed = parse_review_board_url(url)
        assert parsed is not None, provider
        assert parsed.source == provider
        assert parsed.identity.startswith(provider + ":")
        assert parsed.kind == "posting"

    for blocked in (
        "https://ats.rippling.com/acme/jobs/123",
        "https://acme.bamboohr.com/careers/45",
        "https://job-boards.eu.greenhouse.io/acme",
        "http://jobs.lever.co/acme",
        "https://jobs.gem.com.evil.example/acme/post-1",
    ):
        assert parse_review_board_url(blocked) is None, blocked


def test_known_catalog_and_routes_cover_all_twelve_with_manual_opt_in(tmp_path):
    default_catalog, _ = known_catalog(DEFAULT_REGISTRY)
    assert {source for source, _ in default_catalog.values()} == PROVIDERS

    full_catalog, held = known_catalog(DEFAULT_REGISTRY, include_manual=True)
    assert {source for source, _ in full_catalog.values()} == ALL_PROVIDERS
    assert "ashby:deepgram" in held

    called = []

    def stub(source, identity=None):
        called.append(source)
        extra = {}
        if source == "workday":
            extra["retry_not_before"] = (NOW + timedelta(hours=9)).isoformat()
        elif source == "personio":
            extra["review_only"] = [
                {
                    "title": "Software Engineer",
                    "url": "https://personio.jobs.personio.de/job/2919628",
                    "posting_signal": None,
                    "review_reason": "needs_original_date_proof",
                }
            ]
        return {"status": "rate_limited" if source == "workday" else "success", "requests": 1, **extra}

    def readers_factory(active, brief, now, on_review_report=None):
        return existing_readers(
            active, brief, now,
            core=lambda route, *_: stub(route.source if hasattr(route, "source") else "workable"),
            optional=lambda source, *_, **_kw: stub(source),
            europe=lambda source, *_, **_kw: stub(source),
            on_review_report=on_review_report,
        )

    history = BoardHistory(tmp_path / "all12.sqlite")
    result = run_known_review(
        history, registry_path=DEFAULT_REGISTRY, brief=BRIEF_VALUE, now=NOW,
        run="all-twelve-1", enabled=set(ALL_PROVIDERS),
        request_budget=sum(ALL_CAP.values()), make_readers=readers_factory,
        include_manual=True,
    )
    assert set(called) == ALL_PROVIDERS
    assert result["requests"] == 12
    assert result["links_published"] == 0
    assert not result["production_admission"]

    # Automatic planning must still exclude manual-only Workday and Gem by default.
    auto_plan = plan_boards(history.evidence(NOW + timedelta(hours=6)), NOW + timedelta(hours=6), capacity=12)
    assert not ({row.source for row in auto_plan} & {"workday", "gem"})

    # Workday's 3-hour cooldown must keep the throttled board deferred on a follow-up run at +1h.
    throttled_board = next(
        row["board"] for row in result["boards"] if row["board"].startswith("workday:")
    )
    evidence_map = {row.identity: row for row in history.evidence(NOW + timedelta(hours=1))}
    assert evidence_map[throttled_board].next_check == NOW + timedelta(hours=9)
    second = run_known_review(
        history, registry_path=DEFAULT_REGISTRY, brief=BRIEF_VALUE, now=NOW + timedelta(hours=1),
        run="all-twelve-2", enabled={"workday"}, request_budget=1,
        make_readers=readers_factory, include_manual=True,
    )
    assert all(row["board"] != throttled_board for row in second["boards"])


def test_combined_discovery_and_known_checks_share_budget_and_seal_links(tmp_path):
    history = BoardHistory(tmp_path / "combined.sqlite")
    seen_sources = []

    def fake_readers(active, brief, now, on_review_report=None):
        def respond(source, route):
            seen_sources.append(source)
            url = (
                "https://acme.jobs.personio.de/job/100" if source == "personio"
                else "https://apply.workable.com/acme-co/j/ABCD1234" if source == "workable"
                else f"https://example.invalid/{source}"
            )
            if source == "workable":
                return {
                    "status": "success",
                    "requests": 1,
                    "board": "workable:acme-co",
                    "review_only": [
                        {
                            "title": "Software Engineer",
                            "url": url,
                            "posting_signal": (NOW - timedelta(hours=4)).isoformat(),
                            "match_signal": "needs_review",
                        }
                    ],
                }
            return {"status": "success", "requests": 1, "review_only": []}

        return existing_readers(
            active, brief, now,
            core=lambda route, *_: respond(
                route.source if hasattr(route, "source") else "workable", route
            ),
            optional=lambda source, *_, **_kw: respond(source, None),
            europe=lambda source, *_, **_kw: respond(source, None),
            on_review_report=on_review_report,
        )

    page = EmployerPage("Acme", "acme.example", "https://acme.example/careers")
    html = '<a href="https://apply.workable.com/acme-co/j/ABCD1234">Careers</a>'
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"Content-Type": "text/html"}, text=html)
        )
    )
    with client:
        report = run_combined_review(
            history, registry_path=DEFAULT_REGISTRY, brief=BRIEF_VALUE, now=NOW,
            run="combined-1", enabled={"workable", "greenhouse"},
            employer_pages=(page,), http=client, make_readers=fake_readers,
            request_budget=10,
        )
    assert report["discovery_status"] == "success"
    assert report["discovery_requests"] == 1
    assert report["requests"] == 3
    assert report["links_published"] == 0
    assert "workable:acme-co" in {row["board"] for row in report["boards"]}

    # Sealing keeps links encrypted and non-deliverable.
    snapshot = build_review_snapshot(report, now=NOW)
    assert len(snapshot["items"]) == 1
    assert snapshot["items"][0]["provider"] == "workable"
    assert snapshot["items"][0]["delivery_eligible"] is False
    sealed = seal_review_snapshot(snapshot, TEST_KEY)
    assert "acme-co" not in sealed
    assert len(open_review_snapshot(sealed, TEST_KEY)["items"]) == 1


def test_employer_intake_and_two_way_capture_new_boards_across_twelve_providers():
    page = EmployerPage("Acme", "acme.example", "https://acme.example/careers")
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text='<a href="https://acme.jobs.personio.de/job/42">Join us</a>',
            )
        )
    )
    with client:
        intake = inspect_employer_page(page, client=client)
    assert intake.status == "success"
    assert intake.source == "personio"
    assert intake.identity == "personio:acme.jobs.personio.de"

    result = source_two_ways(
        board_run=lambda _: BoardWave(1),
        job_search=lambda _: SearchedLeads(
            1,
            (
                "https://acme.breezy.hr/p/abcdef123456-software-engineer",
                "https://jobs.gem.com/acme/post-42",
                "https://ats.rippling.com/acme/jobs/1",
            ),
        ),
        verify=lambda *_: pytest.fail("review-only leads must not spend direct verification"),
        brief=BRIEF_VALUE, now=NOW, total_requests=6, board_requests=4,
        search_requests=1, verification_requests=1,
    )
    assert dict(result["new_board_leads_only"]) == {
        "breezy:acme": "https://acme.breezy.hr/p/abcdef123456-software-engineer",
        "gem:acme": "https://jobs.gem.com/acme/post-42",
    }
    assert result["links_published"] == 0


def test_recruitee_generic_tenant_reports_explicit_company_id_blocker():
    res = collect_europe_review(
        "recruitee", NOW,
        get=lambda _: pytest.fail("must not fetch without company_id"),
        board_url="https://acme.recruitee.com/api/feeds/offers.xml",
    )
    assert res["status"] == "recruitee_company_id_required"
    assert res["requests"] == 0

    xml = (
        b'<jobs><job><company_id>77</company_id><reference>offer-abc:1</reference>'
        b'<title>Software Engineer</title>'
        b'<url>https://acme.recruitee.com/o/software-engineer</url>'
        b'<posted>2026-12-21T10:00:00Z</posted></job></jobs>'
    )
    ok = collect_europe_review(
        "recruitee", NOW,
        get=lambda url: httpx.Response(
            200, headers={"Content-Type": "application/xml"}, content=xml,
            request=httpx.Request("GET", url),
        ),
        board_url="https://acme.recruitee.com/api/feeds/offers.xml",
        recruitee_company_id="77",
    )
    assert ok["status"] == "reviewed_not_delivery_verified"
    assert len(ok["review_only"]) == 1
    assert ok["review_only"][0]["review_reason"] == "needs_original_date_proof"


def test_supplemental_review_board_urls_routes_optional_and_europe_without_admission():
    captured = []
    report = review_board_urls(
        [
            "https://acme.pinpointhq.com/en/postings/33333333-3333-4333-8333-333333333333",
            "https://acme.teamtailor.com/jobs/8909399-software-engineer",
            "https://apply.workable.com/acme-co/j/ABCD1234",
        ],
        DEFAULT_REGISTRY,
        BRIEF,
        now=NOW,
        job_search=lambda route, *_: (
            captured.append(("core", isinstance(route, SourceTarget), route.board_id)),
            {"status": "success", "requests": 1, "board": f"workable:{route.board_id}"},
        )[1],
        optional_search=lambda source, *_, approved_boards=None: (
            captured.append(("optional", source, approved_boards[source].board_id)),
            {"status": "success", "requests": 1, "board": f"{source}:{approved_boards[source].board_id}"},
        )[1],
        europe_search=lambda source, *_, board_url=None, **_kw: (
            captured.append(("europe", source, board_url)),
            {"status": "reviewed_not_delivery_verified", "requests": 1},
        )[1],
    )
    assert captured == [
        ("optional", "pinpoint", "acme"),
        ("europe", "teamtailor", "https://acme.teamtailor.com/jobs.rss"),
        ("core", True, "acme-co"),
    ]
    assert report["links_published"] == 0
    assert all(row["board_scope"] == "unadmitted_candidate" for row in report["boards"])
    assert EUROPE_BOARD_URLS["teamtailor"] == "https://career.teamtailor.com/jobs.rss"
