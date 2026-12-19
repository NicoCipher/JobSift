from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock

import httpx

from validation.no_neon_discovery.europe import EUROPE_BOARD_URLS, collect_europe_review

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
PERSONIO_BODY = b"""<workzag-jobs><position><id>42</id><name>Software Engineer</name>
<createdAt>2026-12-19T12:00:00Z</createdAt></position></workzag-jobs>"""
TEAMTAILOR_BODY = b"""<rss><channel><item>
<guid>2dbf291a-eaca-491c-a362-658e05a040fe</guid>
<link>https://career.teamtailor.com/jobs/42-engineer</link>
<title>Engineer</title><pubDate>Sat, 19 Dec 2026 12:00:00 +0000</pubDate>
</item></channel></rss>"""


def response(source, content, *, url=None, status=200, headers=None):
    return httpx.Response(
        status,
        request=httpx.Request("GET", url or EUROPE_BOARD_URLS[source]),
        headers=headers or {"Content-Type": "application/xml"},
        content=content,
    )


class EuropeanReviewTest(TestCase):
    def test_personio_does_not_promote_creation_date(self):
        get = Mock(return_value=response("personio", PERSONIO_BODY))
        report = collect_europe_review("personio", NOW, get=get)
        get.assert_called_once_with(EUROPE_BOARD_URLS["personio"])
        self.assertEqual(report["requests"], 1)
        self.assertEqual(report["raw_rows"], 1)
        (lead,) = report["review_only"]
        self.assertIsNone(lead["posting_signal"])
        self.assertEqual(lead["delivery_disposition"], "unverified_review_only")

    def test_teamtailor_does_not_promote_recent_advertised_date(self):
        get = Mock(return_value=response("teamtailor", TEAMTAILOR_BODY))
        report = collect_europe_review("teamtailor", NOW, get=get)
        get.assert_called_once_with(EUROPE_BOARD_URLS["teamtailor"])
        (lead,) = report["review_only"]
        self.assertEqual(lead["posting_signal"], "2026-12-19T12:00:00+00:00")
        self.assertEqual(lead["review_reason"], "advertised_date_only")

    def test_actual_recruitee_offers_shape_does_not_claim_original_date(self):
        xml = b"""<offers><offer><id>42</id><slug>example</slug><title>Engineer</title>
<company_name>Tellent</company_name><careers_url>https://careers.tellent.com/o/example</careers_url>
<published_at>2026-12-19 12:00:00 UTC</published_at></offer></offers>"""
        get = Mock(return_value=response("recruitee", xml))
        report = collect_europe_review("recruitee", NOW, get=get)
        self.assertEqual(report["status"], "reviewed_not_delivery_verified")
        self.assertEqual(report["requests"], 1)
        self.assertEqual(report["normalized"], 1)
        (lead,) = report["review_only"]
        self.assertEqual(lead["review_reason"], "published_date_not_original_vacancy_proof")
        get.assert_called_once_with(EUROPE_BOARD_URLS["recruitee"])
        bad = response("recruitee", xml.replace(b"careers.tellent.com", b"example.com"))
        self.assertEqual(collect_europe_review("recruitee", NOW, get=lambda _: bad)["status"], "parse_failed")

    def test_wrong_board_redirect_rate_limit_incomplete_or_bad_xml(self):
        for data, expected_status in (
            ({"url": "https://foreign.example/jobs.rss"}, "unexpected_response"),
            ({"status": 301}, "unexpected_response"),
            ({"status": 429}, "rate_limited"),
            ({"headers": {"Content-Type": "application/xml", "Content-Length": "1"}},
             "incomplete_or_oversized"),
            ({"content": b"<rss><channel>"}, "parse_failed"),
        ):
            with self.subTest(expected_status=expected_status):
                capture = response("teamtailor", **({"content": TEAMTAILOR_BODY} | data))
                get = Mock(return_value=capture)
                report = collect_europe_review("teamtailor", NOW, get=get)
                self.assertEqual(report["status"], expected_status)
                self.assertEqual(report["requests"], 1)
                self.assertIsNone(report["raw_rows"])
                self.assertEqual(report["review_only"], [])
                get.assert_called_once()
