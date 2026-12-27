"""One no-network usage-only GET and private aggregate receipt."""
import json
import unittest
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from validation import headcount_usage_baseline as baseline, headcount_usage_diagnostic as diagnostic

SENT = datetime(2026, 12, 25, 0, 48, tzinfo=UTC)
RECEIVED = SENT + timedelta(seconds=2)
HEAD = "a" * 40


def response(*, pending=0, header=True, control=0, include_current=True):
    body = {"query_timestamp": (SENT + timedelta(seconds=1)).isoformat(),
        "time_basis": {"requestMetrics": "admitted_at_utc_day", "returnedRecordMetrics": "finalized_at_utc_day",
                       "pendingAndRejections": "included_on_admission_day"}, "group_by": None,
        "data": [{"day": SENT.date().isoformat() if include_current else "2026-12-24", "group": "all",
                  "request_events": 9, "charged_requests": 9, "pending_requests": pending,
                  "rate_limited_requests": 0, "usage_limited_requests": 0, "http_status_2xx": 9,
                  "http_status_3xx": 0, "http_status_4xx": 0, "http_status_5xx": 0,
                  "returned_records": 102, "job_records_returned": 102, "company_records_returned": 0}],
        "private_marker": "not-for-output"}
    headers = {"Content-Type": "application/json", "X-Data-Requests-Window": "day",
               "X-Data-Requests-Used": "10", "X-Data-Requests-Limit": "1000", "X-Data-Requests-Remaining": "990",
               "X-Data-Records-Used": "100", "X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "99900",
               "X-Data-Records-Reset": "2027-01-01T00:00:00Z", "X-Data-Records-Charged": str(control)}
    if not header:
        headers.pop("X-Data-Requests-Used")
    return httpx.Response(200, headers=headers, stream=httpx.ByteStream(json.dumps(body).encode()))


class UsageBaselineTests(unittest.TestCase):
    def run_case(self, **kwargs):
        calls, captured = [], []
        def reply(request):
            calls.append(request)
            return response(**kwargs)
        ticks = iter((SENT, RECEIVED))
        report = diagnostic.diagnose("jc_live_synthetic", transport=httpx.MockTransport(reply),
                                     clock=lambda: next(ticks), monotonic=lambda: 0, capture_floor=captured.append)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.path, "/v1/usage/analytics")
        self.assertNotIn("not-for-output", json.dumps(report))
        return report, captured

    def test_verified_floor_encrypted_exact_run_and_recipient(self):
        report, captured = self.run_case()
        self.assertEqual(report["result"], "verified_response_shape")
        self.assertEqual(len(captured), 1)
        receipt = captured[0]
        self.assertEqual((receipt["monthly_record_floor"], receipt["daily_requests"], receipt["control_charge"]), (102, 10, 0))
        key = generate_recipient_key()
        envelope = baseline.seal_receipt(receipt, recipient_public_key(key), run=123, head=HEAD)
        self.assertNotIn(b"monthly_record_floor", envelope)
        self.assertEqual(baseline.open_receipt(key, envelope, run=123, head=HEAD), receipt)
        with self.assertRaises(ValueError):
            baseline.open_receipt(key, envelope, run=124, head=HEAD)
        with self.assertRaises(Exception):
            baseline.open_receipt(generate_recipient_key(), envelope, run=123, head=HEAD)

    def test_unknown_or_nonzero_pending_and_charge_hold(self):
        for kwargs in ({"pending": 1}, {"header": False}, {"control": 1}, {"include_current": False}):
            with self.subTest(kwargs=kwargs):
                report, captured = self.run_case(**kwargs)
                self.assertEqual(report["result"], "held")
                self.assertEqual(captured, [])

    def test_hosted_scope_requires_exact_run_main_owner_and_branch(self):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "NicoCipher/JobSift",
            "GITHUB_REPOSITORY_ID": "1356268330", "GITHUB_REPOSITORY_OWNER_ID": "155632225", "GITHUB_ACTOR_ID": "155632225",
            "GITHUB_ACTOR": "NicoCipher", "GITHUB_TRIGGERING_ACTOR": "NicoCipher", "GITHUB_WORKFLOW": "Review source search",
            "GITHUB_WORKFLOW_REF": baseline.WORKFLOW_REF, "GITHUB_REF": baseline.REF, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": HEAD,
            "GITHUB_WORKFLOW_SHA": HEAD, "HCL_USAGE_EXPECTED_SHA": HEAD, "GITHUB_RUN_ID": "123", "HCL_US_APPROVED_RUN_ID": "123"}
        self.assertTrue(baseline.hosted_baseline_scope(env))
        for change in ({"GITHUB_RUN_ID": "124"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REF": "refs/heads/main"},
                       {"GITHUB_ACTOR_ID": "12"}, {"NEON_DATABASE_URL": "sentinel"}, {"HCL_USAGE_EXPECTED_SHA": "b" * 40}):
            self.assertFalse(baseline.hosted_baseline_scope(env | change))


if __name__ == "__main__":
    unittest.main()
