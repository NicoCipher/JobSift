"""No-network real US-only discovery, employer verification and encryption."""
import hashlib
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
from job_scout.private_delivery_evidence import open_private_delivery_evidence, seal_private_delivery_evidence

RUN = 12345
REF = "refs/heads/diagnostic/headcount-us-wide-proof-once-dec27"
ENV = {
    "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_ID": "1356268330",
    "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_REPOSITORY_OWNER_ID": "155632225",
    "GITHUB_ACTOR_ID": "155632225", "GITHUB_ACTOR": "NicoCipher", "HCL_US_TRIGGER_ACTOR": "NicoCipher",
    "GITHUB_WORKFLOW": "Review source search",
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
            assert request.url.params["posted_since"] == (now - timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ")
            assert request.url.params["work_arrangement"] == "remote"
            if request.url.path == "/v1/jobs/count":
                if mode in {"posting_only", "posting_only_stale"}:
                    # Provider's known application-URL query contract excludes
                    # this posting-only page; no list request for zero count.
                    count = 0 if request.url.params.get("has_application_url") == "true" else 3
                    return httpx.Response(200, json={"count": count})
                return httpx.Response(200, json={"count": 0 if mode == "zero_count" else 500})
            assert request.url.path == "/v1/jobs"
            limit = 3 if mode in {"posting_only", "posting_only_stale"} else 50
            assert request.url.params["limit"] == str(limit)
            # Build original provider-shaped records, not pre-verified jobs.
            data = []
            for i in range(limit):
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
            if mode in {"mixed", "unsupported", "lever"}:
                for i, record in enumerate(data):
                    if mode == "unsupported" or mode == "mixed" and i < 47:
                        url = f"https://job-boards.greenhouse.io/example{i}/jobs/{7000000000+i}"
                        record["postings"] = [{"source": "greenhouse", "posting_status": "listed",
                                               "posting_url": {"state": "known", "value": url},
                                               "application_url": {"state": "known", "value": url}}]
                    elif mode == "lever":
                        url = f"https://jobs.lever.co/example{i}/22222222-2222-2222-2222-{i:012d}"
                        record["postings"] = [{"source": "lever", "posting_status": "listed",
                                               "posting_url": {"state": "known", "value": url},
                                               "application_url": {"state": "known", "value": url+"/apply"}}]
            if mode in {"posting_only", "posting_only_stale"}:
                for record in data:
                    record["postings"][0].pop("application_url")
                    # Recent source hint/repost never replaces original employer publication.
                    record["postings"][0]["source_posted_at"] = (now - timedelta(hours=1)).isoformat()
                data[1]["postings"][0].pop("posting_url")  # URL-less record
                data[2]["postings"][0]["posting_url"] = {"state": "known", "value": "https://example.invalid/unmapped"}
            if mode == "duplicate":
                data = [data[0]] * limit
            if mode == "bad_shape":
                return httpx.Response(200, json={"data": {"unknown": True}}, headers={"X-Data-Records-Charged": "0"})
            if mode == "ambiguous":
                for record in data:
                    record["postings"][0]["source_posting_id"] = "contradictory fixture"
            if mode == "overreturn":
                data.append(None)
            if mode == "malformed_row":
                data[-1] = None
            headers = ({} if mode == "missing_charge" else {"X-Data-Records-Charged":
                       "0" if mode == "zero_charge" else "invalid" if mode == "unknown_charge" else str(limit)})
            return httpx.Response(200, json={"data": data}, headers=headers)

        def employer(request):
            employer_calls.append(str(request.url))
            if request.url.host == "api.lever.co":
                board, posting = request.url.path.split("/")[-2:]
                canonical = f"https://jobs.lever.co/{board}/{posting}"
                return httpx.Response(200, json={
                    "id": posting, "text": "Senior Software Engineer", "hostedUrl": canonical,
                    "applyUrl": canonical + "/apply", "workplaceType": "remote", "country": "US",
                    "categories": {"location": "Remote, US"},
                    "createdAt": int((now - timedelta(hours=8)).timestamp()*1000),
                    "descriptionPlain": "Remote US software engineering",
                })
            if request.url.host == "api.smartrecruiters.com":
                if mode == "throttled":
                    return httpx.Response(429)
                board, posting = request.url.path.split("/")[-3::2]
                canonical = f"https://jobs.smartrecruiters.com/{board}/{posting}-role"
                hours = 80 if mode in {"stale", "posting_only_stale"} else 8
                return httpx.Response(200, json={
                    "id": posting, "name": "Sales Associate" if mode == "wrong_role" else "Senior Software Engineer", "active": True,
                    "releasedDate": None if mode == "missing_date" else (now - timedelta(hours=hours)).isoformat(),
                    "postingUrl": canonical, "applyUrl": canonical+"/apply",
                    "company": {"identifier": board, "name": f"Example {board.removeprefix('example')}"},
                    "location": {"country": "gb" if mode == "wrong_region" else "us", "remote": mode != "onsite", "city": "Remote" if mode != "onsite" else "Office"},
                    "jobAd": {"sections": {"jobDescription": {"text": "Remote software engineer role"}}},
                })
            if mode == "closed":
                return httpx.Response(410)
            if mode == "redirect" and request.url.path.endswith("/apply"):
                return httpx.Response(302, headers={"Location": str(request.url).removesuffix("/apply")})
            return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                                  headers={"Content-Type": "text/html"})

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ENV if env is None else env, clear=True), \
                patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")), \
                patch("job_scout.headcountlabs.time.sleep", return_value=None), \
                httpx.Client(transport=httpx.MockTransport(index), trust_env=False) as hc, \
                httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as ac:
            path = Path(tmp)/"private.enc"
            evidence_path = Path(tmp)/"delivery.enc"
            kwargs = dict(private_us_once=True, max_records=50, max_employer_requests=5,
                          check_application_forms=True, api_key="jc_live_synthetic", now=now,
                          hcl_client=hc, ats_client=ac,
                          private_report_recipient=crypto.recipient_public_key(key), private_report_output=path,
                          private_report_run_id=RUN, private_report_attempt=1,
                          private_delivery_evidence_output=evidence_path)
            kwargs.update(overrides)
            result = verify.run_live_job_level_check(**kwargs)
            rows = crypto.open_private_link_report(key, path.read_bytes(), run_id=RUN, attempt=1) if path.exists() else ()
            self.assertEqual(bool(rows), evidence_path.exists())
            if rows:
                raw = evidence_path.read_bytes()
                self.assertNotIn(b"Example", raw)
                evidence = open_private_delivery_evidence(
                    key, raw, run_id=RUN, attempt=1, head_sha=ENV["GITHUB_SHA"],
                )
                self.assertEqual(evidence.form_url, rows[0].url)
                self.assertEqual(evidence.job.source, rows[0].provider)
                self.assertTrue(evidence.requires_employer_recheck)
                self.assertNotIn("description", evidence.job.model_dump())
                self.assertNotIn("raw_metadata", evidence.job.model_dump())
                self.assertTrue(evidence.source_record_id.startswith("synthetic-"))
                self.assertEqual(evidence.form_requests, result["form_requests_sent"])
                self.assertEqual(evidence.decision, "strong_match")
                self.assertEqual(evidence.form_body_sha256, hashlib.sha256(
                    b'<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'
                ).hexdigest())
                for altered in ({"run_id": RUN+1}, {"attempt": 2}, {"head_sha": "b"*40}):
                    context = {"run_id": RUN, "attempt": 1, "head_sha": ENV["GITHUB_SHA"], **altered}
                    with self.assertRaisesRegex(ValueError, "private delivery evidence rejected"):
                        open_private_delivery_evidence(key, raw, **context)
                with self.assertRaisesRegex(ValueError, "private delivery evidence rejected"):
                    open_private_delivery_evidence(crypto.generate_recipient_key(), raw, run_id=RUN,
                                                   attempt=1, head_sha=ENV["GITHUB_SHA"])
                with self.assertRaisesRegex(ValueError, "private delivery evidence rejected"):
                    open_private_delivery_evidence(key, raw[:-2]+b'xx', run_id=RUN,
                                                   attempt=1, head_sha=ENV["GITHUB_SHA"])
                invalid = evidence.model_copy(update={"form_url": "https://example.invalid/wrong"})
                with self.assertRaisesRegex(ValueError, "private delivery evidence rejected"):
                    seal_private_delivery_evidence(crypto.recipient_public_key(key), invalid,
                                                   run_id=RUN, attempt=1, head_sha=ENV["GITHUB_SHA"])
        return result, source_calls, employer_calls, rows

    def test_actual_positive(self):
        result, index, employer, rows = self.run_case()
        self.assertEqual(index, ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"])
        crypto.validate_private_us_summary(result)
        self.assertEqual(result["api_records_consumed"], 50)
        self.assertEqual(result["raw_indexed_records"], 50)
        self.assertEqual(result["provider_records_charged"], 50)
        self.assertEqual(len(employer), 4)
        self.assertEqual(result["employer_requests_sent"], 4)
        self.assertEqual(result["detail_requests_sent"], 3)
        self.assertEqual(result["form_requests_sent"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].region, "us")
        self.assertTrue(rows[0].application_form_visible)
        self.assertEqual(result["prefilter_counts"]["eligible"], 50)
        self.assertEqual(sum(result["detail_counts"].values()), 3)
        self.assertEqual(result["detail_counts"]["selected_for_review"], 3)
        self.assertEqual(result["form_outcomes"]["visible"], 1)
        self.assertNotIn("Example", str(result))

    def test_negative_evidence(self):
        for mode in ("stale", "wrong_region", "wrong_role", "onsite", "missing_date", "closed", "throttled"):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                self.assertLessEqual(len(index), 3)
                self.assertLessEqual(len(employer), 5)
                self.assertFalse(rows)
                self.assertEqual(result["private_report_rows"], 0)
                crypto.validate_private_us_summary(result)
                self.assertEqual(sum(result["detail_counts"].values()), result["detail_requests_sent"])
                self.assertEqual(sum(result["form_outcomes"].values()), int(result["form_requests_sent"] > 0))

    def test_form_scope_prefilters_and_caps_physical_calls(self):
        for mode, expected_details, expected_forms, expected_rows in (
            ("mixed", 3, 1, 1), ("unsupported", 0, 0, 0),
            ("lever", 3, 1, 1), ("ambiguous", 0, 0, 0), ("duplicate", 0, 0, 0),
            ("redirect", 3, 2, 1), ("throttled", 1, 0, 0),
        ):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                crypto.validate_private_us_summary(result)
                self.assertEqual(len(index), 3)
                self.assertEqual(result["provider_records_charged"], 50)
                if mode == "mixed":
                    self.assertEqual(result["prefilter_counts"]["outside_private_provider_scope"], 47)
                    self.assertEqual(result["prefilter_counts"]["eligible"], 3)
                if mode in {"ambiguous", "duplicate"}:
                    self.assertEqual(result["prefilter_counts"]["identity_ambiguous"], 50)
                self.assertEqual(result["detail_requests_sent"], expected_details)
                self.assertEqual(result["form_requests_sent"], expected_forms)
                self.assertEqual(len(employer), expected_details + expected_forms)
                self.assertEqual(len(rows), expected_rows)
                self.assertTrue(all("lever.co" in call or "smartrecruiters.com" in call for call in employer))
                if mode == "redirect":
                    self.assertEqual(employer[-2].removesuffix("/apply"), employer[-1])

    def test_posting_only_query_preserves_final_native_proof(self):
        for mode, forms, expected_rows in (("posting_only", 1, 1), ("posting_only_stale", 0, 0)):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                crypto.validate_private_us_summary(result)
                self.assertEqual(index, ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"])
                self.assertEqual(result["raw_indexed_records"], 3)
                self.assertEqual(result["provider_records_charged"], 3)
                self.assertEqual(result["form_capable_leads"], 1)
                self.assertEqual(result["detail_requests_sent"], 1)
                self.assertEqual(result["form_requests_sent"], forms)
                self.assertEqual(len(employer), 1 + forms)
                self.assertEqual(len(rows), expected_rows)

    def test_unauthorized_context_and_options(self):
        for bad in ({"GITHUB_RUN_ATTEMPT": "2"}, {"HCL_US_APPROVED_RUN_ID": "12346"},
                    {"HCL_US_EXPECTED_SHA": "b"*40}, {"NEON_DATABASE_URL": "synthetic"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_case(env={**ENV, **bad})
        for bad in ({"max_records": 51}, {"max_records": 10}, {"max_employer_requests": 6},
                    {"europe_rehearsal_countries": ["DE"]}, {"check_application_forms": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_case(**bad)

    def test_charge_contradictions_and_raw_rows(self):
        for mode, expected in (("zero_charge", 0), ("missing_charge", None), ("unknown_charge", None),
                               ("overreturn", 50)):
            with self.subTest(mode=mode):
                result, index, employer, rows = self.run_case(mode=mode)
                self.assertEqual(len(index), 3)
                self.assertEqual(result["provider_records_charged"], expected)
                self.assertEqual(result["raw_indexed_records"], 51 if mode == "overreturn" else 50)
                self.assertEqual(result["status"], "held")
                self.assertFalse(employer)
                self.assertFalse(rows)
                if mode == "overreturn":
                    with self.assertRaises(ValueError):
                        crypto.validate_private_us_summary(result)
                else:
                    crypto.validate_private_us_summary(result)
        result, _, _, _ = self.run_case(mode="malformed_row")
        self.assertEqual(result["raw_indexed_records"], 50)
        self.assertEqual(result["prefilter_counts"]["malformed_row"], 1)
        crypto.validate_private_us_summary(result)

    def test_unknown_and_empty_partition(self):
        result, index, employer, rows = self.run_case(mode="zero_count")
        crypto.validate_private_us_summary(result)
        self.assertEqual(len(index), 2)
        self.assertEqual(sum(result["prefilter_counts"].values()), 0)
        self.assertFalse(employer or rows)
        result, index, employer, rows = self.run_case(mode="bad_shape")
        crypto.validate_private_us_summary(result)
        self.assertIsNone(result["raw_indexed_records"])
        self.assertIsNone(result["prefilter_counts"])
        self.assertFalse(employer or rows)

    def test_form_partition_physical_count(self):
        r = {"application_proofs": {"synthetic": "form_body_held"}, "application_proof_requests": {"synthetic": 1}}
        self.assertEqual(verify._private_form_partition(r, 1)["held_unknown"], 1)
        for routing, physical in ((r, 2), ({**r, "application_proofs": {}}, 1),
                                  ({**r, "application_proof_requests": {"synthetic": True}}, 1),
                                  ({"application_proofs": {"a": "visible_application_controls", "b": "visible_application_controls"},
                                    "application_proof_requests": {"a": 1, "b": 1}}, 2)):
            with self.assertRaises(ValueError):
                verify._private_form_partition(routing, physical)

    def test_forged_summary(self):
        result, _, _, _ = self.run_case()
        for bad in ({"prefilter_counts": {**result["prefilter_counts"], "eligible": True}},
                    {"detail_counts": {**result["detail_counts"], "selected_for_review": 2}},
                    {"detail_counts": {**result["detail_counts"], "selected_for_review": 0, "stale": 3}},
                    {"form_outcomes": {**result["form_outcomes"], "visible": 0}},
                    {"prefilter_counts": {**result["prefilter_counts"], "raw_title": 0}},
                    {"status": "held"}, {"api_requests_sent": 0}, {"raw_indexed_records": 0},
                    {"provider_records_charged": 0}, {"list_attempted": False},
                    {"employer_requests_sent": 0}, {"api_records_consumed": 0},
                    {"detail_requests_sent": 4}, {"form_requests_sent": 3},
                    {"form_capable_leads": 51}, {"form_capable_leads": 0},
                    {"raw_indexed_records": "synthetic"}, {"form_requests_sent": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                crypto.validate_private_us_summary({**result, **bad})
