"""No-network real US-only discovery, employer verification and encryption."""
import os
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx

from job_scout import headcountlabs_verify as verify
from job_scout import private_link_report as crypto

RUN = 12345
REF = "refs/heads/diagnostic/headcount-us-proof-once-dec26"
ENV = {
    "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_ID": "1356268330",
    "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_WORKFLOW": "Review source search",
    "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + REF,
    "GITHUB_REF": REF, "GITHUB_SHA": "a" * 40, "GITHUB_WORKFLOW_SHA": "a" * 40,
    "HCL_US_EXPECTED_SHA": "a" * 40, "HCL_US_APPROVED_RUN_ID": str(RUN),
    "GITHUB_RUN_ID": str(RUN), "GITHUB_RUN_ATTEMPT": "1", "JOBSIFT_PERSISTENCE_BACKEND": "sqlite",
}


class USOnce(unittest.TestCase):
    def run_case(self, mode="fresh", env=None, **overrides):
        now = datetime.now(UTC)
        source_calls, employer_calls = [], []
        key = crypto.generate_recipient_key()

        def index(request):
            source_calls.append(request.url.path)
            if request.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            assert request.url.params["country"] == "US"
            if request.url.path == "/v1/jobs/count":
                return httpx.Response(200, json={"count": 10})
            assert request.url.path == "/v1/jobs"
            assert request.url.params["limit"] == "10"
            # Build original provider-shaped records, not pre-verified jobs.
            data = []
            for i in range(10):
                url = f"https://jobs.smartrecruiters.com/Example{i}/{7000000000+i}-role"
                data.append({
                    "job_id": f"synthetic-{i}", "employer_name": {"state": "known", "value": f"Example {i}"},
                    "title": {"state": "known", "value": "Senior Software Engineer"},
                    "work_arrangement": {"state": "known", "value": "remote"},
                    "locations": [{"state": "known", "value": {"country": "US"}}],
                    "currentness": "current", "stale": False,
                    "postings": [{"source": "smartrecruiters", "posting_status": "listed",
                                  "posting_url": {"state": "known", "value": url},
                                  "application_url": {"state": "known", "value": url+"/apply"},
                                  "source_posted_at": None}],
                })
            if mode == "overreturn":
                data.append(None)
            if mode == "malformed_row":
                data[-1] = None
            headers = ({} if mode == "missing_charge" else {"X-Data-Records-Charged":
                       "0" if mode == "zero_charge" else "invalid" if mode == "unknown_charge" else "10"})
            return httpx.Response(200, json={"data": data}, headers=headers)

        def employer(request):
            employer_calls.append(str(request.url))
            if request.url.host == "api.smartrecruiters.com":
                board, posting = request.url.path.split("/")[-3::2]
                canonical = f"https://jobs.smartrecruiters.com/{board}/{posting}-role"
                hours = 80 if mode == "stale" else 8
                return httpx.Response(200, json={
                    "id": posting, "name": "Senior Software Engineer", "active": True,
                    "releasedDate": (now - timedelta(hours=hours)).isoformat(),
                    "postingUrl": canonical, "applyUrl": canonical+"/apply",
                    "company": {"identifier": board, "name": f"Example {board.removeprefix('example')}"},
                    "location": {"country": "gb" if mode == "wrong_region" else "us", "remote": True, "city": "Remote"},
                    "jobAd": {"sections": {"jobDescription": {"text": "Remote software engineer role"}}},
                })
            if mode == "closed":
                return httpx.Response(410)
            return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                                  headers={"Content-Type": "text/html"})

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ENV if env is None else env, clear=True), \
                patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")), \
                patch("job_scout.headcountlabs.time.sleep", return_value=None), \
                httpx.Client(transport=httpx.MockTransport(index), trust_env=False) as hc, \
                httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as ac:
            path = Path(tmp)/"private.enc"
            kwargs = dict(private_us_once=True, max_records=10, max_employer_requests=5,
                          check_application_forms=True, api_key="jc_live_synthetic", now=now,
                          hcl_client=hc, ats_client=ac,
                          private_report_recipient=crypto.recipient_public_key(key), private_report_output=path,
                          private_report_run_id=RUN, private_report_attempt=1)
            kwargs.update(overrides)
            result = verify.run_live_job_level_check(**kwargs)
            rows = crypto.open_private_link_report(key, path.read_bytes(), run_id=RUN, attempt=1) if path.exists() else ()
        return result, source_calls, employer_calls, rows

    def test_actual_positive(self):
        result, index, employer, rows = self.run_case()
        self.assertEqual(index, ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"])
        crypto.validate_private_us_summary(result)
        self.assertEqual(result["api_records_consumed"], 10)
        self.assertEqual(result["raw_indexed_records"], 10)
        self.assertEqual(result["provider_records_charged"], 10)
        self.assertEqual(len(employer), 5)
        self.assertEqual(result["employer_requests_sent"], 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].region, "us")
        self.assertTrue(rows[0].application_form_visible)
        self.assertNotIn("Example", str(result))

    def test_negative_evidence(self):
        for mode in ("stale", "wrong_region", "closed"):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                self.assertLessEqual(len(index), 3)
                self.assertLessEqual(len(employer), 5)
                self.assertFalse(rows)
                self.assertEqual(result["private_report_rows"], 0)

    def test_unauthorized_context_and_options(self):
        for bad in ({"GITHUB_RUN_ATTEMPT": "2"}, {"HCL_US_APPROVED_RUN_ID": "12346"},
                    {"HCL_US_EXPECTED_SHA": "b"*40}, {"NEON_DATABASE_URL": "synthetic"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_case(env={**ENV, **bad})
        for bad in ({"max_records": 11}, {"max_employer_requests": 6},
                    {"europe_rehearsal_countries": ["DE"]}, {"check_application_forms": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_case(**bad)

    def test_charge_contradictions_and_raw_rows(self):
        for mode, expected in (("zero_charge", 0), ("missing_charge", None), ("unknown_charge", None),
                               ("overreturn", 10)):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                self.assertEqual(len(index), 3)
                self.assertEqual(result["provider_records_charged"], expected)
                self.assertEqual(result["raw_indexed_records"], 11 if mode == "overreturn" else 10)
                self.assertEqual(result["status"], "held")
                self.assertFalse(employer)
                self.assertFalse(rows)
                if mode == "overreturn":
                    with self.assertRaises(ValueError):
                        crypto.validate_private_us_summary(result)
                else:
                    crypto.validate_private_us_summary(result)
        result, _, _, _ = self.run_case(mode="malformed_row")
        self.assertEqual(result["raw_indexed_records"], 10)
        crypto.validate_private_us_summary(result)

    def test_forged_summary(self):
        result, _, _, _ = self.run_case()
        for bad in ({"status": "held"}, {"api_requests_sent": 0}, {"raw_indexed_records": 0},
                    {"provider_records_charged": 0}, {"list_attempted": False},
                    {"employer_requests_sent": 0}, {"api_records_consumed": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                crypto.validate_private_us_summary({**result, **bad})
