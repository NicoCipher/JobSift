from unittest import TestCase

from job_scout.yield_trial import METRICS, summarize


class TestTrial(TestCase):
    def setUp(self):
        self.report = {
            "fan_in": {
                "run_id": "a",
                "replayed": False,
                "collection_started_at": "2026-12-14T01:00:00Z",
                "collection_completed_at": "2026-12-14T01:00:30Z",
                "metrics": dict(dict.fromkeys(METRICS, 1), targets_attempted=3),
            }
        }

    def test_unknown_is_not_zero(self):
        result = summarize([self.report])
        self.assertEqual(result["collection_seconds"], 30)
        for key in ("unique_added", "verified_new", "db_transfer_bytes", "verified_per_100_checks"):
            self.assertIsNone(result[key])

    def test_unique_intersection_with_shared_region(self):
        url = "https://example.org/job"
        result = summarize(
            [self.report], {"new_links": [url, url, url + "2"]}, {url: "both", url + "3": "US"}, 40
        )
        self.assertEqual(result["verified_new"], 1)
        self.assertEqual(result["unverified_added"], 1)
        self.assertEqual(result["by_region"], {"US": 0, "Europe": 0, "both": 1})
        self.assertEqual(result["verified_per_100_checks"], 33.3333)

    def test_bad_receipts(self):
        with self.assertRaises(ValueError):
            summarize([self.report] * 2)
        self.report["fan_in"]["replayed"] = True
        with self.assertRaises(ValueError):
            summarize([self.report])
        self.report["fan_in"]["replayed"] = False
        self.report["fan_in"]["metrics"]["targets_failed"] = 0
        with self.assertRaises(ValueError):
            summarize([self.report])
