from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase

import httpx

from job_scout.domain.models import SearchBrief
from validation.workable_provider_v1.compare import (
    DEFAULT_BOARDS,
    MAX_REQUESTS,
    BoundedRead,
    compare_providers,
)

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
BRIEF = Path("config/search_briefs/taiwo_software_remote_us_v2.json")


def sample_row(index: int) -> dict:
    return {
        "shortcode": f"ABCDEF{index:04d}",
        "title": "Software Engineer",
        "created_at": "2026-12-18",
        "published_on": "2026-12-18",
    }


def mock_factory(count: int):
    def factory(provider: str, allowance: int) -> BoundedRead:
        def respond(request: httpx.Request) -> httpx.Response:
            if provider != "workable":
                return httpx.Response(200, json={"jobs": []})
            if "/api/v1/" in request.url.path:
                return httpx.Response(200, json={"jobs": [sample_row(i) for i in range(count)]})
            code = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={
                "shortcode": code,
                "title": "Software Engineer",
                "state": "published",
                "isInternal": False,
                "published": "2026-12-18T00:00:00Z",
                "workplace": "remote",
                "location": {"country": "United States"},
            })
        return BoundedRead(provider, allowance, upstream=httpx.MockTransport(respond))
    return factory


class ComparisonTests(TestCase):
    def setUp(self):
        self.brief = SearchBrief.model_validate_json(BRIEF.read_text(encoding="utf-8"))

    def test_every_provider_runs_and_two_workable_details_fit_per_board(self):
        result = compare_providers(
            DEFAULT_BOARDS, self.brief, now=NOW, transport_factory=mock_factory(2)
        )
        self.assertEqual(set(result["providers"]), set(DEFAULT_BOARDS))
        self.assertEqual(result["requests"], 10)
        self.assertEqual(result["links_published"], 0)
        self.assertEqual(result["cutoff"], "2026-12-16T13:00:00+00:00")
        self.assertTrue(all(row["complete"] for row in result["providers"]["workable"]))
        self.assertEqual([row["in_window"] for row in result["providers"]["workable"]], [2, 2])
        self.assertEqual(
            result["providers"]["ashby"][0]["date_basis"], "last_published_not_first_verified"
        )

    def test_extra_workable_details_are_partial_at_the_global_cap(self):
        result = compare_providers(
            DEFAULT_BOARDS, self.brief, now=NOW, transport_factory=mock_factory(4)
        )
        self.assertEqual(result["requests"], MAX_REQUESTS)
        self.assertEqual([row["status"] for row in result["providers"]["workable"]],
                         ["partial", "partial"])
        self.assertEqual([row["in_window"] for row in result["providers"]["workable"]], [3, 3])

    def test_transport_never_follows_a_redirect_or_accepts_an_outside_host(self):
        calls = []
        def respond(request):
            calls.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://example.org/"})
        transport = BoundedRead("ashby", 1, upstream=httpx.MockTransport(respond))
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            with self.assertRaises(httpx.ConnectError):
                client.get("https://example.org/posting-api/job-board/sample")
            result = client.get("https://api.ashbyhq.com/posting-api/job-board/sample")
            self.assertEqual(result.status_code, 302)
            with self.assertRaises(httpx.ConnectError):
                client.get("https://api.ashbyhq.com/posting-api/job-board/another")
        self.assertEqual(calls, ["api.ashbyhq.com"])

    def test_invalid_or_duplicate_board_stops_before_fetch(self):
        for values in (("same", "same"), ("../outside",), ("a", "b", "c")):
            boards = {**DEFAULT_BOARDS, "workable": values}
            with self.assertRaises(ValueError):
                compare_providers(boards, self.brief, now=NOW)
