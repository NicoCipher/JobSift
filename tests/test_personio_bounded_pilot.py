import json
from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock

from validation.personio_public_feed_v1.pilot import BoardReview, DetailSnapshot, review_pilot
from validation.personio_public_feed_v1.review import PersonioLead

NOW = datetime(2026, 12, 17, 11, 24, tzinfo=UTC)
ONE = "https://one.jobs.personio.com/job/11"
TWO = "https://two.jobs.personio.de/job/22"
TITLE = "Software Engineer"


def snapshot(url=ONE, position="11-249123", day="2026-12-16"):
    j = json.dumps({"@type": "JobPosting", "identifier": {"value": position},
                    "title": TITLE, "datePosted": day})
    return DetailSnapshot(url, f'<script type="application/ld+json">{j}</script>'.encode(), NOW)


class PersonioPilotTest(TestCase):
    def setUp(self):
        self.boards = [BoardReview("one", "com", ("11",)), BoardReview("two", "de", ("22",))]
        self.feed = Mock(side_effect=[(PersonioLead("11", TITLE, ONE),),
                                      (PersonioLead("22", TITLE, TWO),)])
        self.detail = Mock(side_effect=[snapshot(), snapshot(TWO, "22", "2026-12-14")])

    def run_pilot(self, boards=None, budget=6):
        return review_pilot(self.boards if boards is None else boards, fetch_feed=self.feed,
                            fetch_detail=self.detail, clock=lambda: NOW, request_budget=budget)

    def test_feed_to_exact_detail_classifies_dates_without_delivery(self):
        r = self.run_pilot()
        self.assertEqual(r["requests_used"], 4)
        self.assertEqual([x["status"] for x in r["results"]], ["within_window", "cutoff_uncertain"])
        self.assertFalse(r["delivery_allowed"])
        self.assertTrue(all(not row["original_date_verified"] for row in r["results"]))

    def test_reserved_budget_and_previously_seen_prevent_extra_detail_reads(self):
        self.boards[0] = BoardReview("one", "com", ("11",), frozenset({"11"}))
        r = self.run_pilot(budget=2)
        self.assertEqual([x["status"] for x in r["results"]], ["previously_seen", "budget_held"])
        self.detail.assert_not_called()

    def test_failed_attempt_still_counts_and_foreign_snapshot_cannot_supply_date(self):
        self.detail.side_effect = [None, snapshot(ONE, "22")]
        r = self.run_pilot()
        self.assertEqual(r["requests_used"], 4)
        self.assertEqual([x["status"] for x in r["results"]], ["unknown", "unknown"])

    def test_wrong_schema_id_is_not_a_verified_date(self):
        self.detail.side_effect = [snapshot(position="111"), snapshot(TWO, "22")]
        r = self.run_pilot()
        self.assertEqual(r["results"][0]["status"], "unknown")

    def test_invalid_scope_never_fetches(self):
        with self.assertRaises(ValueError):
            self.run_pilot(boards=self.boards + [BoardReview("third", "de", ("31",))])
        self.feed.assert_not_called()

    def test_missing_board_is_distinct_from_missing_position(self):
        self.feed.side_effect = [None, ()]
        r = self.run_pilot()
        self.assertEqual([x["status"] for x in r["results"]], ["feed_unverified", "not_in_feed"])
        self.detail.assert_not_called()
