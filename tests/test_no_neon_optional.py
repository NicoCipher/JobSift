import json
from datetime import UTC, datetime

import httpx
import pytest

from job_scout.domain.models import SearchBrief, SourceTarget
from validation.no_neon_discovery.optional import OPTIONAL_PROVIDERS, _Meter, collect_optional

NOW = datetime(2026, 12, 20, 15, tzinfo=UTC)
STAMP = "2026-12-20T10:00:00Z"
TITLE = "Software Engineer"
BRIEF = SearchBrief(client_id="optional-review", target_roles=["Software Engineer"])
TARGET = SourceTarget(board_id="fixture", company="Fixture")
PIN_ID = "da09d9d9-2981-48d3-bb05-021850c1ba5a"
BREEZY_ID = "1234567890ab"


def _detail(title, ident, apply):
    payload = {
        "@type": "JobPosting", "title": title, "datePosted": STAMP,
        "identifier": {"value": ident}, "jobLocationType": "TELECOMMUTE",
        "jobLocation": {"address": {"addressCountry": "US"}},
        "applicantLocationRequirements": {"@type": "Country", "name": "United States"},
        "description": "Build software from anywhere in the United States.",
    }
    return f'<script type="application/ld+json">{json.dumps(payload)}</script><a href="{apply}">Apply</a>'


@pytest.mark.parametrize("source", OPTIONAL_PROVIDERS)
def test_real_parser_returns_observations_without_certifying_freshness(source):
    calls = []
    def handler(request):
        calls.append(request.url.path)
        assert "Cookie" not in request.headers and "Authorization" not in request.headers
        if source == "pinpoint":
            path = f"/en/postings/{PIN_ID}"
            if request.url.path == "/postings.json":
                return httpx.Response(200, json={"data": [{
                    "path": path, "url": str(request.url.copy_with(path=path)),
                    "title": TITLE, "workplace_type": "remote", "job": {"id": "123"},
                    "description": "<p>Build software. Fully remote in the United States.</p>",
                }]}, headers={"Set-Cookie": "test=ignored"})
            return httpx.Response(200, text=_detail(TITLE, PIN_ID, path + "/applications/new"))
        if source == "breezy":
            path = f"/p/{BREEZY_ID}"
            if request.url.path == "/json":
                return httpx.Response(200, json=[{
                    "name": TITLE, "id": BREEZY_ID, "friendly_id": BREEZY_ID,
                    "published_date": STAMP,
                    "locations": [{"is_remote": True, "remote_details": {"value": "remote"}}],
                }])
            return httpx.Response(200, text=_detail(TITLE, BREEZY_ID, path + "/apply"))
        row = {
            "id": "example-post", "absolute_url": "https://jobs.gem.com/fixture/example-post",
            "internal_job_id": "internal-A", "requisition_id": "R-14", "title": TITLE,
            "first_published_at": STAMP, "location": {"name": "United States"},
            "location_type": "remote", "content": "<p>Fully remote in United States</p>",
        }
        return httpx.Response(200, json=[row] if request.url.path.endswith("/") else row)
    report = collect_optional(source, BRIEF, NOW, approved_boards={source: TARGET},
                              make_transport=lambda: httpx.MockTransport(handler))
    assert report["status"] == "success", report
    assert report["requests"] == len(calls) == 2
    assert report["normalized"] == 1
    assert len(report["review_only"]) == 1
    assert report["review_only"][0]["original_vacancy_date_verified"] is False
    assert report["review_only"][0]["delivery_disposition"] == "unverified_review_only"


def test_unapproved_board_does_not_initialize_transport():
    def unreachable():
        pytest.fail("no transport may be initialized for an unapproved board")
    for source in OPTIONAL_PROVIDERS:
        result = collect_optional(source, BRIEF, NOW, approved_boards={}, make_transport=unreachable)
        assert result["status"] == "no_approved_board"
        assert result["requests"] == 0


def test_gem_throttle_is_not_a_successful_zero():
    report = collect_optional("gem", BRIEF, NOW, approved_boards={"gem": TARGET},
                              make_transport=lambda: httpx.MockTransport(
                                  lambda _: httpx.Response(429)
                              ))
    assert report["status"] == "rate_limited"
    assert report["requests"] == 1
    assert report["review_only"] == []


def test_transport_denies_bad_paths_hosts_methods_and_auth():
    reached = []
    def handler(req):
        reached.append(req)
        return httpx.Response(200)
    meter = _Meter("pinpoint", TARGET, httpx.MockTransport(handler))
    valid = "https://fixture.pinpointhq.com/postings.json"
    for req in (
        httpx.Request("GET", "https://other.pinpointhq.com/postings.json"),
        httpx.Request("GET", "https://fixture.pinpointhq.com/anything"),
        httpx.Request("GET", valid + "?test=1"),
        httpx.Request("POST", valid), httpx.Request("GET", valid, headers={"Cookie": "x=y"}),
    ):
        with pytest.raises(httpx.ConnectError):
            meter.handle_request(req)
    assert not reached
    meter.handle_request(httpx.Request("GET", valid))
    with pytest.raises(httpx.ConnectError):
        meter.handle_request(httpx.Request("GET", valid))
    assert meter.sent == len(reached) == 1


def _gem_report(*, n=4, invalid_list=False, failure=None, low_priority=False):
    rows = [
        {
            "id": f"post-{i}", "absolute_url": f"https://jobs.gem.com/fixture/post-{i}",
            "internal_job_id": f"internal-{i}", "requisition_id": f"R-{i}", "title": TITLE,
            "first_published_at": STAMP, "location": {"name": "United States"},
            "location_type": "remote", "content": "<p>Fully remote in United States</p>",
        }
        for i in range(n)
    ]
    if low_priority:
        for record in rows[1:]:
            record["title"] = "Office Administrator"
    if invalid_list:
        rows.append(rows[0])
    details = {r["id"]: r for r in rows}

    class InterruptedBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"id":'
            raise httpx.ReadError("fixture response body interrupted")

    def serve(request):
        if request.url.path.endswith("/"):
            if failure == "list_network":
                raise httpx.ReadTimeout("fixture timed out", request=request)
            return httpx.Response(200, json=rows)
        record = details[request.url.path.rsplit("/", 1)[-1]]
        if failure == "network":
            raise httpx.ReadTimeout("fixture timed out", request=request)
        if failure == "body_network":
            return httpx.Response(200, stream=InterruptedBody())
        if failure == "identity":
            record = record | {"internal_job_id": "different-id"}
        if failure == "date":
            record = record | {"first_published_at": "2026-12-20T11:00:00Z"}
        return httpx.Response(200, json=record)

    return collect_optional("gem", BRIEF, NOW, approved_boards={"gem": TARGET},
                            make_transport=lambda: httpx.MockTransport(serve))


def test_gem_budget_only_is_not_a_provider_fault():
    report = _gem_report()
    assert report["status"] == "partial_budget"
    assert report["requests"] == 4
    assert report["raw_rows"] == 4
    assert report["review_gap_counts"] == {"outside_detail_budget": 1}


@pytest.mark.parametrize("fault", ["identity", "date", "network", "body_network"])
def test_gem_partial_attribution_counts_detail_stop_and_budget_separately(fault):
    report = _gem_report(failure=fault)
    is_network = fault.endswith("network")
    assert report["status"] == ("partial_network" if is_network else "partial_evidence")
    assert report["requests"] == 2
    assert report["review_gap_counts"] == {
        "outside_detail_budget": 1,
        "within_budget_not_attempted_after_stop": 2,
        "detail_network" if is_network else "detail_identity_or_proof_mismatch": 1,
    }
    assert report["review_only"] == []


def test_gem_duplicate_list_identity_is_counted_before_budgeting():
    report = _gem_report(n=3, invalid_list=True)
    assert report["status"] == "partial_evidence"
    assert report["raw_rows"] == 4
    assert report["requests"] == 3
    assert report["review_gap_counts"] == {"invalid_or_conflicting_list_identity": 2}


def test_gem_list_network_has_no_invented_list_or_budget_counts():
    report = _gem_report(failure="list_network")
    assert report["status"] == "network_failure"
    assert report["raw_rows"] is None
    assert report["review_gap_counts"] == {"list_network": 1}


def test_gem_saves_details_when_list_already_shows_weak_fit():
    report = _gem_report(low_priority=True)
    assert report["requests"] == 2
    assert report["raw_rows"] == 4 and report["normalized"] == 1
    assert report["review_gap_counts"] == {"outside_recent_remote_focus": 3}
    assert report["status"] != "success"
    assert not report["review_only"] or all(
        row["delivery_disposition"] == "unverified_review_only" for row in report["review_only"]
    )
