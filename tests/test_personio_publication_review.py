from datetime import UTC, datetime, timedelta
from unittest import TestCase

from validation.personio_public_feed_v1.publication import assess_date_posted
from validation.personio_public_feed_v1.review import PersonioLead

URL = "https://fixture.jobs.personio.com/job/12345"
NOW = datetime(2026, 12, 17, 11, 16, tzinfo=UTC)


def assess(**changes):
    args = {
        "lead": PersonioLead("12345", "Software Engineer", URL),
        "official_url": URL,
        "position_id": "12345",
        "date_posted": "2026-12-14",
        "observed_open_at": NOW,
        "now": NOW,
    }
    return assess_date_posted(**(args | changes))


class PersonioPublicationTest(TestCase):
    def test_day_only_does_not_create_a_time_at_the_cutoff(self):
        result = assess()
        self.assertEqual(result.disposition, "cutoff_uncertain")
        self.assertLess(result.earliest_possible, NOW - timedelta(hours=72))
        self.assertGreater(result.latest_possible, NOW - timedelta(hours=72))

    def test_whole_possible_date_range_can_be_fresh_or_stale(self):
        self.assertEqual(assess(date_posted="2026-12-16").disposition, "within_window")
        self.assertEqual(assess(date_posted="2026-12-13").disposition, "cutoff_uncertain")
        self.assertEqual(assess(date_posted="2026-12-12").disposition, "stale")

    def test_exact_inclusive_cutoff(self):
        self.assertEqual(
            assess(date_posted="2026-12-14T12:16:00+01:00").disposition, "within_window",
        )
        self.assertEqual(
            assess(date_posted="2026-12-14T12:15:59.999999+01:00").disposition, "stale",
        )

    def test_mismatch_stale_capture_and_invalid_dates_are_unknown(self):
        for changes in (
            {"official_url": "https://other.jobs.personio.com/job/12345"},
            {"position_id": "555"},
            {"observed_open_at": NOW - timedelta(minutes=6)},
            {"observed_open_at": NOW + timedelta(seconds=1)},
            {"date_posted": "2026-12-14T12:16:00"},
            {"date_posted": "2026-12-14T12:16:00+16:00"},
            {"date_posted": "2026-12-17T13:00:00Z"},
            {"date_posted": "2026-02-30"},
            {"date_posted": None},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(assess(**changes).disposition, "unknown")
