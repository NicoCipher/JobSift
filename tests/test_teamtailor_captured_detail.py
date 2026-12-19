from datetime import UTC, datetime
from unittest import TestCase

from validation.teamtailor_rss_v1.detail_review import review_captured_detail

BASE = "https://harperjames.teamtailor.com/jobs/"
SHAPE = {"@type": "JobPosting", "title": "Senior Engineer", "datePosted": "2026-12-17T09:57:21+00:00",
         "applicantLocationRequirements": {"@type": "Country", "name": "United Kingdom"}, "jobLocationType": "TELECOMMUTE"}
NOW = datetime(2026, 12, 19, 12, 30, tzinfo=UTC)

class DetailReview(TestCase):
    def sample(self, **edits):
        return review_captured_detail(**({"canonical_url": BASE+"8901520-senior-engineer",
                                         "feed_url": BASE+"8901520-senior-developer",
                                         "posting": SHAPE, "apply_control_visible": True,
                                         "allowed_countries": {"united kingdom"}, "now": NOW} | edits))

    def test_observed_advertised_date_same_id_title_change_stays_manual(self):
        result = self.sample()
        self.assertEqual(result.disposition, "fresh_advertised_manual_review")
        self.assertEqual(result.advertised_at.isoformat(), "2026-12-17T09:57:21+00:00")
        self.assertFalse(result.first_publication_verified)

    def test_different_job_is_held(self):
        self.assertEqual(self.sample(canonical_url=BASE+"8901521-senior-engineer").disposition,"listing_mismatch")

    def test_foreign_host_is_held(self):
        self.assertEqual(self.sample(canonical_url="https://others.teamtailor.com/jobs/8901520-senior-engineer").disposition,"listing_mismatch")

    def test_apply_signal_missing_is_held(self):
        self.assertEqual(self.sample(apply_control_visible=False).disposition,"apply_unconfirmed")

    def test_hybrid_or_region_missing_held(self):
        self.assertEqual(self.sample(posting=SHAPE|{"jobLocationType":""}).disposition,"remote_unconfirmed")
        self.assertEqual(self.sample(allowed_countries={"united states"}).disposition,"region_unconfirmed")

    def test_missing_zone_and_stale(self):
        self.assertEqual(self.sample(posting=SHAPE|{"datePosted":"2026-12-17"}).disposition,"advertised_date_unusable")
        self.assertEqual(self.sample(posting=SHAPE|{"datePosted":"2026-12-16T09:57:21+00:00"}).disposition,"stale_advertised")

    def test_cli_emits_review_only_json_from_one_saved_capture(self):
        import json
        import subprocess
        import sys
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "posting.json"
            path.write_text(json.dumps({
                "canonical_url": BASE + "8901520-senior-engineer",
                "candidate_url": BASE + "8901520-senior-developer",
                "posting": SHAPE, "apply_control_visible": True,
            }), encoding="utf-8")
            result = subprocess.run([
                sys.executable, "-m", "validation.teamtailor_rss_v1.detail_review",
                str(path), "--country", "United Kingdom", "--as-of", NOW.isoformat(),
            ], capture_output=True, text=True, check=True, timeout=5)
        out = json.loads(result.stdout)
        self.assertTrue(out["review_only"])
        self.assertFalse(out["first_publication_verified"])
        self.assertEqual(out["advertised_at"], "2026-12-17T09:57:21+00:00")
