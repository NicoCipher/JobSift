from datetime import UTC, datetime, timedelta
from unittest import TestCase

from validation.personio_public_feed_v1.review import review_personio_feed

NOW = datetime(2026, 12, 17, 11, tzinfo=UTC)
ORIGIN = "https://fixture-board.jobs.personio.de"
ROW = b"""
<position><id>87654</id><name>Backend Software Engineer</name>
<createdAt>2026-12-17T10:30:00Z</createdAt>
<jobDescriptions><jobDescription><name>About the role</name>
<value><![CDATA[<p>Software development</p>]]></value></jobDescription>
</jobDescriptions></position>"""


def feed(*rows: bytes) -> bytes:
    return b"<workzag-jobs>" + b"".join(rows) + b"</workzag-jobs>"


def review(**changes):
    args = {
        "board": "fixture-board",
        "zone": "de",
        "response_url": ORIGIN + "/xml",
        "status": 200,
        "redirected": False,
        "bounded_complete": True,
        "observed_at": NOW,
        "now": NOW,
        "body": feed(ROW),
    }
    return review_personio_feed(**(args | changes))


class PersonioTest(TestCase):
    def test_exposes_official_listing_without_treating_created_at_as_posted(self):
        (lead,) = review()
        self.assertEqual(lead.position_id, "87654")
        self.assertEqual(lead.title, "Backend Software Engineer")
        self.assertEqual(lead.listing_url, ORIGIN + "/job/87654")
        self.assertIsNone(lead.original_posted_at)

    def test_supports_exact_dot_com_english_feed(self):
        origin = ORIGIN.replace(".de", ".com")
        (lead,) = review(zone="com", response_url=origin + "/xml?language=en")
        self.assertEqual(lead.listing_url, origin + "/job/87654")

    def test_empty_feed_is_distinct_from_unknown_response(self):
        self.assertEqual(review(body=feed()), ())
        self.assertIsNone(review(body=b"<html>Temporarily unavailable</html>"))

    def test_untrusted_or_stale_capture_fails_closed(self):
        for change in (
            {"status": 429},
            {"redirected": True},
            {"bounded_complete": False},
            {"observed_at": NOW - timedelta(minutes=6)},
            {"observed_at": NOW + timedelta(seconds=1)},
            {"observed_at": NOW.replace(tzinfo=None)},
            {"response_url": ORIGIN + ".example/xml"},
            {"response_url": ORIGIN + "/job/87654"},
            {"response_url": ORIGIN + "/xml?language=en&other=1"},
            {"response_url": ORIGIN.replace(".de", ".com") + "/xml"},
            {"board": "other-board"},
        ):
            with self.subTest(change=change):
                self.assertIsNone(review(**change))

    def test_ambiguous_or_oversized_feed_is_not_usable(self):
        for body in (
            feed(ROW, ROW),
            feed(ROW.replace(b"87654", b"../789")),
            feed(ROW.replace(b"<id>", b"<id>123</id><id>")),
            feed(b"<position><id>11</id></position>"),
            feed(b" " * 1_000_001),
            feed(*([ROW] * 501)),
            b"<!DOCTYPE workzag-jobs [<!ENTITY x 'abc'>]>" + feed(ROW),
            feed(ROW).decode().encode("utf-16"),
            feed(ROW)[:-2],
        ):
            with self.subTest(size=len(body)):
                self.assertIsNone(review(body=body))
