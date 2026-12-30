from datetime import UTC, datetime
from unittest import TestCase

from validation.teamtailor_rss_v1.review import SeenLead, parse_feed, review_leads

HOST = "careers.fixture.com"
ORIGIN = f"https://{HOST}"
GUID = "6c05907f-9f6e-41ee-a0a3-4083ed2cc38d"
OTHER = "268c8ab4-a151-489b-b83a-fc0fb1517682"
NOW = datetime(2026, 12, 17, 11, 35, tzinfo=UTC)


def item(position="123", guid=GUID, timestamp="Thu, 17 Dec 2026 09:43:09 +0100"):
    return (
        f"<item><guid>{guid}</guid><link>{ORIGIN}/jobs/{position}-software-engineer</link>"
        f"<pubDate>{timestamp}</pubDate><title>Software Engineer</title>"
        "<description><![CDATA[Develop backend software.]]></description>"
        "<remoteStatus>hybrid</remoteStatus></item>"
    )


def parse(*items, **changes):
    body = ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()
    args = {"host": HOST, "response_url": ORIGIN + "/jobs.rss", "status": 200,
            "redirected": False, "complete_body": True, "body": body}
    return parse_feed(**(args | changes))


class TeamtailorReviewTest(TestCase):
    def test_exact_advertised_date_and_remote_hint_are_not_delivery_proof(self):
        (lead,) = parse(item())
        self.assertEqual(lead.advertised_at, datetime(2026, 12, 17, 8, 43, 9, tzinfo=UTC))
        self.assertEqual(lead.remote_status, "hybrid")
        (result,) = review_leads((lead,), (), now=NOW)
        self.assertEqual(result.disposition, "needs_original_date_proof")
        self.assertFalse(result.first_publication_verified)

    def test_refreshed_guid_or_id_never_becomes_new(self):
        (lead,) = parse(item())
        for old in (SeenLead(GUID, "999", None), SeenLead(OTHER, "123", None)):
            with self.subTest(old=old):
                (result,) = review_leads((lead,), (old,), now=NOW)
                self.assertEqual(result.disposition, "previously_seen")

    def test_exact_copied_job_with_new_id_and_guid_remains_held(self):
        (known,) = parse(item())
        leads = parse(item("456", OTHER))
        history = (SeenLead(known.guid, known.position_id, known.content_fingerprint),)
        (result,) = review_leads(leads, history, now=NOW)
        self.assertEqual(result.disposition, "possible_repost")

    def test_unknown_and_stale_advertised_dates(self):
        for stamp, expected in (
            ("Thu, 17 Dec 2026 09:43:09", "unknown_advertised_date"),
            ("Thu, 17 Dec 2026 23:43:09 +0100", "unknown_advertised_date"),
            ("Tue, 01 Dec 2026 09:43:09 +0100", "stale_advertised_date"),
        ):
            with self.subTest(stamp=stamp):
                (result,) = review_leads(parse(item(timestamp=stamp)), (), now=NOW)
                self.assertEqual(result.disposition, expected)

    def test_wrong_origin_redirect_duplicate_or_damaged_feed_is_uncertain(self):
        self.assertEqual(parse(), ())
        self.assertIsNone(parse(item(), item("123", OTHER)))
        self.assertIsNone(parse(item().replace(HOST, "other.example")))
        self.assertIsNone(parse(item(), response_url=ORIGIN + "/jobs.rss?per_page=100"))
        self.assertIsNone(parse(item(), redirected=True))
        self.assertIsNone(parse(item(), complete_body=False))
        self.assertIsNone(parse(body=b"<!DOCTYPE rss><rss><channel/></rss>"))
