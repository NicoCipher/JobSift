from datetime import UTC, datetime
from unittest import TestCase

from validation.recruitee_xml_v1.review import parse_feed, review_leads

NOW = datetime(2026, 12, 18, 17, tzinfo=UTC)
ORIGIN = "https://fixture.recruitee.com"


def row(
    *,
    reference="offer-s2q0p:263368",
    slug="backend-software-engineer",
    host="fixture.s.recruitee.com",
    posted="2026-12-18T16:55:00-00:00",
    company_id="28877",
):
    # Synthetic version of the vendor XML example; not a captured live employer.
    return f"""
    <job>
      <reference><![CDATA[ {reference} ]]></reference>
      <company_id>{company_id}</company_id>
      <title><![CDATA[ Backend Software Engineer ]]></title>
      <remote>true</remote><hybrid>false</hybrid>
      <url><![CDATA[ https://{host}/l/en/o/{slug}?source=fixture-board ]]></url>
      <posted><![CDATA[ {posted} ]]></posted>
      <updated>2026-12-18T16:59:00Z</updated>
    </job>
    """


def parse(*jobs, **changes):
    args = {
        "tenant": "fixture", "company_id": "28877",
        "response_url": ORIGIN + "/api/feeds/offers.xml", "status": 200,
        "redirected": False, "complete_body": True, "observed_at": NOW,
        "body": ("<jobs>" + "".join(jobs) + "</jobs>").encode(),
    }
    return parse_feed(**(args | changes))


class RecruiteeReviewTest(TestCase):
    def test_positive_capture_parses_list_date_but_cannot_verify_original_date(self):
        (lead,) = parse(row())
        self.assertEqual(lead.feed_added_at, datetime(2026, 12, 18, 16, 55, tzinfo=UTC))
        self.assertEqual(
            lead.listing_url, "https://fixture.s.recruitee.com/l/en/o/backend-software-engineer",
        )
        (result,) = review_leads((lead,))
        self.assertEqual(result.disposition, "needs_original_date_proof")
        self.assertIsNone(result.original_posted_at)
        self.assertFalse(result.delivery_allowed)

    def test_republication_and_copy_cannot_become_eligible(self):
        old = parse(row(posted="2026-10-01T10:00:00Z"))
        examples = (
            (row(), "previously_seen"),
            (row(reference="offer-new:263369"), "previously_seen"),
            (row(slug="backend-engineer"), "previously_seen"),
            (
                row(reference="offer-new:263369", slug="backend-engineer"),
                "needs_original_date_proof",
            ),
        )
        for job, disposition in examples:
            with self.subTest(disposition=disposition):
                (result,) = review_leads(parse(job), old)
                self.assertEqual(result.disposition, disposition)
                self.assertFalse(result.delivery_allowed)

    def test_no_cross_company_identity_guessing(self):
        historical = parse(row(company_id="28888"), company_id="28888")
        (result,) = review_leads(parse(row()), historical)
        self.assertEqual(result.disposition, "needs_original_date_proof")

    def test_missing_naive_future_and_invalid_dates_do_not_fall_back_to_update(self):
        for posted in ("", "2026-12-18", "2026-12-18T16:58:00", "2026-12-18T17:01:00Z",
                       "2026-12-12T18:00:00+16:00", "2026-12-18T25:59:00Z"):
            with self.subTest(posted=posted):
                (result,) = review_leads(parse(row(posted=posted)))
                self.assertEqual(result.disposition, "feed_date_unknown")
                self.assertIsNone(result.lead.feed_added_at)
                self.assertIsNone(result.original_posted_at)

    def test_wrong_board_partial_capture_duplicates_and_bad_xml_fail_closed(self):
        self.assertEqual(parse(), ())
        self.assertIsNone(parse(row(), row(slug="other-slug")))
        self.assertIsNone(parse(row(), row(reference="offer-other:263369")))
        self.assertIsNone(parse(row(company_id="28888")))
        self.assertIsNone(parse(row(host="fixture.s.recruitee.com.evil.example")))
        self.assertIsNone(parse(row().replace("<posted>", "<posted /><posted>")))
        for changes in (
            {"status": 401}, {"status": 302}, {"redirected": True}, {"complete_body": False},
            {"response_url": ORIGIN + "/api/offers.xml"}, {"observed_at": NOW.replace(tzinfo=None)},
            {"body": b"<!DOCTYPE jobs [<!ENTITY example 'text'>]><jobs></jobs>"},
            {"body": b"<jobs><job>"}, {"body": b" " * 1_000_001},
        ):
            with self.subTest(changes=tuple(changes)):
                self.assertIsNone(parse(row(), **changes))
