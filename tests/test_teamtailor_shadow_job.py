import unittest
from datetime import UTC, datetime

from job_scout.domain.models import CollectionStatus, RemoteStatus, SourceTarget
from validation.teamtailor_rss_v1.collect import BoardCapture
from validation.teamtailor_rss_v1.review import FeedLead, SeenLead
from validation.teamtailor_rss_v1.shadow_job import collect_for_shadow

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
TARGET = SourceTarget(board_id="sample", company="Sample")
LEAD = FeedLead("2dbf291a-eaca-491c-a362-658e05a040fe", "42",
                "https://sample.teamtailor.com/jobs/42-engineer", "Software Engineer",
                NOW, "fingerprint", "fully")


class NativeShadowTests(unittest.TestCase):
    def test_recent_ad_date_does_not_grant_delivery_fields(self):
        result = collect_for_shadow(TARGET, now=NOW, fetch=lambda b: BoardCapture(b, "collected", (LEAD,)))
        self.assertEqual(result.status, CollectionStatus.SUCCESS)
        self.assertEqual(result.raw_postings_received, 1)
        job = result.jobs[0]
        self.assertEqual(job.remote_status, RemoteStatus.UNKNOWN)
        self.assertIsNone(job.posted_at)
        self.assertIsNone(job.apply_url)
        self.assertTrue(job.raw_metadata["review_only"])
        self.assertFalse(job.raw_metadata["first_publication_verified"])

    def test_known_or_copied_listings_do_not_become_new_jobs(self):
        for old in (SeenLead(LEAD.guid, "1", None), SeenLead("older", "1", LEAD.content_fingerprint)):
            result = collect_for_shadow(TARGET, now=NOW, history=(old,),
                                        fetch=lambda b: BoardCapture(b, "collected", (LEAD,)))
            self.assertEqual(result.raw_postings_received, 1)
            self.assertEqual(result.jobs, [])

    def test_rate_limit_and_wrong_board_are_not_success(self):
        result = collect_for_shadow(TARGET, now=NOW, fetch=lambda b: BoardCapture(b, "rate_limited"))
        self.assertEqual(result.status, CollectionStatus.RATE_LIMITED)
        result = collect_for_shadow(TARGET, now=NOW, fetch=lambda _b: BoardCapture("other", "collected"))
        self.assertEqual(result.status, CollectionStatus.PARSE_FAILURE)

