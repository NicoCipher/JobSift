from datetime import UTC, datetime, timedelta
from unittest import TestCase

from job_scout.domain.models import CollectionStatus, RemoteStatus, SourceTarget
from validation.personio_public_feed_v1.shadow_job import normalize_shadow_xml

NOW = datetime(2026, 12, 19, 13, tzinfo=UTC)
ROW = b"""
<position><id>42</id><name>Backend Engineer</name>
<createdAt>2026-12-19T12:59:00Z</createdAt>
<office>United States</office><workModel>remote</workModel></position>
"""
BODY = b"<workzag-jobs>" + ROW + b"</workzag-jobs>"


def replay(zone="de", **changes):
    host = f"fixture.jobs.personio.{zone}"
    args = {
        "target": SourceTarget(board_id=host, company="Fixture", employer_id="fixture"),
        "tenant": "fixture", "zone": zone, "response_url": "https://" + host + "/xml?language=en",
        "status": 200, "redirected": False, "complete_body": True,
        "observed_at": NOW, "now": NOW, "body": BODY,
    }
    return normalize_shadow_xml(**(args | changes))


class PersonioNativeShadowTest(TestCase):
    def test_recent_feed_row_is_native_but_never_delivery_ready(self):
        result = replay()
        self.assertEqual(result.status, CollectionStatus.SUCCESS)
        self.assertEqual(result.raw_postings_received, 1)
        (job,) = result.jobs
        self.assertEqual(job.id, "personio:fixture.jobs.personio.de:42")
        self.assertEqual(job.employer_id, "fixture")
        self.assertIsNone(job.posted_at)
        self.assertIsNone(job.apply_url)
        self.assertFalse(job.eligible_countries)
        self.assertEqual(job.remote_status, RemoteStatus.UNKNOWN)
        self.assertEqual(job.raw_metadata, {
            "review_only": True, "first_publication_verified": False,
        })

    def test_zone_is_not_inferred_from_label_or_position_id(self):
        self.assertNotEqual(replay("de").jobs[0].id, replay("com").jobs[0].id)
        self.assertEqual(
            replay(target=SourceTarget(board_id="fixture.jobs.personio.com", company="Fixture"))
            .status,
            CollectionStatus.INVALID_TARGET,
        )

    def test_empty_success_is_distinct_from_partial_failed_or_wrong_capture(self):
        result = replay(body=b"<workzag-jobs/>")
        self.assertEqual(result.status, CollectionStatus.SUCCESS)
        self.assertEqual(result.raw_postings_received, 0)
        self.assertEqual(result.jobs, [])
        for changes in (
            {"complete_body": False}, {"response_url": "https://other.jobs.personio.de/xml"},
            {"observed_at": NOW - timedelta(minutes=6)},
            {"body": b"<workzag-jobs>" + ROW + ROW + b"</workzag-jobs>"},
        ):
            with self.subTest(changes=tuple(changes)):
                result = replay(**changes)
                self.assertEqual(result.status, CollectionStatus.PARSE_FAILURE)
                self.assertEqual(result.jobs, [])

    def test_rate_limit_and_redirect_are_failures(self):
        self.assertEqual(replay(status=429).status, CollectionStatus.RATE_LIMITED)
        self.assertEqual(replay(redirected=True).status, CollectionStatus.PROVIDER_ERROR)
