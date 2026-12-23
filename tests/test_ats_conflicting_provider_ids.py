import json
from datetime import UTC, datetime
from unittest import TestCase

import httpx

from job_scout.collectors.breezy import BreezyCollector
from job_scout.collectors.pinpoint import PinpointCollector
from job_scout.domain.models import CollectionStatus, SourceTarget

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
TARGET = SourceTarget(board_id="example", company="Example")


class ConflictingProviderIdsTest(TestCase):
    def test_breezy_conflicting_rows_never_request_the_ambiguous_detail(self):
        bad = {"id": "100000000abc", "friendly_id": "100000000abc-engineer",
               "name": "Software Engineer", "published_date": "2026-12-18T10:00:00Z"}
        alternate = {**bad, "name": "Platform Engineer"}
        good = {**bad, "id": "200000000abc", "friendly_id": "200000000abc-engineer"}
        for pair in ((bad, alternate), (alternate, bad)):
            calls = []

            def serve(request: httpx.Request, calls=calls, pair=pair) -> httpx.Response:
                calls.append(request.url.path)
                if request.url.path == "/json":
                    return httpx.Response(200, json=[*pair, good])
                path = request.url.path
                markup = json.dumps({"@type": "JobPosting", "title": "Software Engineer"})
                return httpx.Response(
                    200, text=f'<script type="application/ld+json">{markup}</script>'
                    f'<a href="{path}/apply">Apply</a>',
                )
            with httpx.Client(transport=httpx.MockTransport(serve)) as client:
                result = BreezyCollector(client, clock=lambda: NOW).collect(TARGET)
            self.assertEqual(calls, ["/json", "/p/200000000abc-engineer"])
            self.assertEqual(result.status, CollectionStatus.PARTIAL)
            self.assertEqual([job.source_job_id for job in result.jobs], [good["id"]])
            self.assertIsNone(result.jobs[0].posted_at)

    def test_pinpoint_conflicting_parents_never_request_the_ambiguous_detail(self):
        first = "da09d9d9-2981-48d3-bb05-021850c1ba5a"
        second = "da09d9d9-2981-48d3-bb05-021850c1ba5b"
        origin = "https://example.pinpointhq.com"
        bad = {"id": "42", "path": f"/en/postings/{first}",
               "url": f"{origin}/en/postings/{first}", "job": {"id": "517"},
               "title": "Software Engineer", "workplace_type": "remote"}
        alternate = {**bad, "job": {"id": "518"}}
        good = {**bad, "id": "43", "path": f"/en/postings/{second}",
                "url": f"{origin}/en/postings/{second}"}
        for pair in ((bad, alternate), (alternate, bad)):
            calls = []

            def serve(request: httpx.Request, calls=calls, pair=pair) -> httpx.Response:
                calls.append(request.url.path)
                if request.url.path == "/postings.json":
                    return httpx.Response(200, json={"data": [*pair, good]})
                markup = json.dumps({
                    "@type": "JobPosting", "identifier": {"value": second},
                    "title": "Software Engineer", "datePosted": "2026-12-18T10:00:00Z",
                    "jobLocationType": "TELECOMMUTE",
                })
                return httpx.Response(
                    200, text=f'<script type="application/ld+json">{markup}</script>'
                    f'<a href="/en/postings/{second}/applications/new">Apply</a>',
                )
            with httpx.Client(transport=httpx.MockTransport(serve)) as client:
                result = PinpointCollector(client, clock=lambda: NOW).collect(TARGET)
            self.assertEqual(calls, ["/postings.json", f"/en/postings/{second}"])
            self.assertEqual(result.status, CollectionStatus.PARTIAL)
            self.assertEqual([job.source_job_id for job in result.jobs], [second])
            self.assertIsNone(result.jobs[0].posted_at)

