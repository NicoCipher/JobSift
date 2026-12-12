from datetime import UTC, datetime

import httpx

from job_scout.collectors.breezy import BreezyCollector
from job_scout.domain.models import CollectionStatus, RemoteStatus, SourceTarget

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
ID = "1234567890ab"
FRIENDLY = ID + "-senior-engineer"
ROW = {
    "id": ID,
    "friendly_id": FRIENDLY,
    "name": "Senior Engineer",
    "url": "https://evil.invalid/redirect",
    "published_date": "2026-12-12T01:00:00Z",
    "locations": [
        {
            "country": {"id": "US"},
            "name": "United States",
            "is_remote": True,
            "remote_details": {"value": "remote-location"},
        }
    ],
}
TARGET = SourceTarget(board_id="example", company="Example")


def page(date="2026-12-10", apply=True):
    return (
        '<script type="application/ld+json">{"@type":"JobPosting","title":"Senior Engineer","datePosted":"'
        + date
        + '","description":"<p>Build APIs</p>"}</script>'
        + ('<a href="/p/' + FRIENDLY + '/apply">Apply</a>' if apply else "")
    )


def collect(*, rows=None, detail=None, response=None, budget=12, target=TARGET):
    calls = []

    def route(req):
        calls.append(str(req.url))
        if req.url.path == "/json":
            return (
                response
                if response is not None
                else httpx.Response(200, json=[ROW] if rows is None else rows)
            )
        return (
            detail
            if isinstance(detail, httpx.Response)
            else httpx.Response(200, text=page() if detail is None else detail)
        )

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        r = BreezyCollector(client, budget=budget, clock=lambda: NOW).collect(target)
    return r, calls


def test_only_board_host_and_job_page_date_are_used():
    r, calls = collect()
    assert r.status is CollectionStatus.SUCCESS
    assert calls == ["https://example.breezy.hr/json", f"https://example.breezy.hr/p/{FRIENDLY}"]
    job = r.jobs[0]
    assert job.posted_at == datetime(2026, 12, 10, tzinfo=UTC)
    assert job.remote_status is RemoteStatus.REMOTE
    assert job.eligible_countries == {"United States"}
    assert str(job.apply_url).endswith("/" + FRIENDLY + "/apply")


def test_refresh_does_not_rewrite_the_first_publication():
    r, _ = collect(detail=page("2024-11-06"))
    assert r.jobs[0].posted_at.year == 2024
    later, _ = collect(detail=page("2026-12-13"))
    assert later.jobs[0].posted_at is None
    unknown, calls = collect(rows=[{**ROW, "published_date": "2026-10-01T08:00:00Z"}])
    assert unknown.jobs[0].posted_at is None and len(calls) == 1


def test_missing_active_detail_or_budget_exhaustion_is_partial():
    for opts in ({"detail": page(apply=False)}, {"detail": httpx.Response(429)}, {"budget": 0}):
        r, _ = collect(**opts)
        assert r.status is CollectionStatus.PARTIAL
        assert r.jobs[0].posted_at is None and r.jobs[0].apply_url is None


def test_mixed_workplaces_and_hidden_locations_are_not_promoted():
    second = {
        "country": {"id": "NG"},
        "hidden": True,
        "is_remote": True,
        "remote_details": {"value": "remote"},
    }
    hybrid = {"country": {"id": "GB"}, "is_remote": True, "remote_details": {"value": "hybrid"}}
    r, _ = collect(rows=[{**ROW, "locations": ROW["locations"] + [second, hybrid]}])
    assert r.jobs[0].eligible_countries == {"United States", "United Kingdom"}
    assert r.jobs[0].remote_status is RemoteStatus.UNKNOWN


def test_empty_board_is_not_an_error_or_uncertain_duplicate():
    assert collect(rows=[])[0].status is CollectionStatus.SUCCESS
    assert collect(response=httpx.Response(404))[0].status is CollectionStatus.INVALID_TARGET
    assert collect(response=httpx.Response(429))[0].status is CollectionStatus.RATE_LIMITED
    assert (
        collect(response=httpx.Response(200, json={}))[0].status is CollectionStatus.PARSE_FAILURE
    )
    assert collect(rows=[ROW, ROW])[0].status is CollectionStatus.PARTIAL
    invalid, reqs = collect(target=SourceTarget(board_id="site.net/path", company="Bad"))
    assert invalid.status is CollectionStatus.INVALID_TARGET and not reqs


def test_a_different_application_link_does_not_verify_the_listing():
    for different in ("https://elsewhere.invalid/p/" + FRIENDLY + "/apply", "/p/other/apply"):
        result, _ = collect(detail=page().replace("/p/" + FRIENDLY + "/apply", different))
        assert result.status is CollectionStatus.PARTIAL
        assert result.jobs[0].posted_at is None
