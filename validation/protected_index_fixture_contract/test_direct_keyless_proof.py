import json
import socket
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx

from validation.protected_index_fixture_contract.direct_keyless_proof import OnceTransport, run
from validation.protected_index_fixture_contract.validate_keyless_summary import validate

NOW = datetime(2026, 12, 25, 8, tzinfo=UTC)


class ProofTests(unittest.TestCase):
    def exercise(self, source, mode="normal", n=6):
        calls = []
        def row(i):
            url = f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+i}-software-role"
            if source == "yubhub":
                return {"id": str(i), "title": "Senior Software Engineer", "company": "Synthetic",
                        "location": "Remote, United States", "work_arrangement": "remote",
                        "source_url": url, "enriched_at": 10}
            return {"id": str(i), "title": "Senior Software Engineer", "company": {"name": "Synthetic"},
                    "atsUrl": url, "pegelUrl": f"https://pegel.berlin/jobs/fixture-{i}",
                    "status": "active", "remoteModeTier": "remote-only"}

        def handle(request):
            calls.append(request.url)
            if len(calls) == 1:
                if mode == "index_hold":
                    return httpx.Response(429)
                rows = [row(i) for i in range(n)]
                if mode == "pre_detail_hold":
                    remote = "work_arrangement" if source == "yubhub" else "remoteModeTier"
                    rows = [None, {"title": "Sales"}, {**row(1), remote: "hybrid"},
                            {**row(2), "source_url" if source == "yubhub" else "atsUrl": "https://example.invalid/post"}]
                if source == "yubhub":
                    self.assertEqual(request.url.params["perPage"], "10")
                    return httpx.Response(200, json={"data": {"jobs": rows}})
                self.assertEqual(request.url.params["pageSize"], "12")
                return httpx.Response(200, json={"data": rows, "publicationEligibilityVersion": 1,
                    "pagination": {"page": 1, "pageSize": 12, "totalCount": n, "totalPages": 1}})
            if request.url.host == "api.smartrecruiters.com":
                if mode == "detail_hold":
                    return httpx.Response(429)
                i = int(request.url.path.split("/")[-1]) - 700000000000
                if i == 3:
                    return httpx.Response(410)
                canonical = f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+i}-software-role"
                return httpx.Response(200, json={
                    "id": str(700000000000+i), "name": "Senior Software Engineer", "active": True,
                    "releasedDate": (NOW-timedelta(hours=80 if i == 2 else 2)).isoformat(),
                    "postingUrl": canonical, "applyUrl": canonical+"/apply",
                    "company": {"identifier": "Synthetic","name": "Synthetic"},
                    "location": {"country": ("de" if source == "yubhub" else "us") if mode == "wrong_region" else
                                 ("us" if source == "yubhub" else "de"), "remote": True,"city":"Remote"},
                    "jobAd": {"sections": {"jobDescription": {"text":"Remote software engineer role"}}}})
            self.assertEqual(request.url.host, "jobs.smartrecruiters.com")
            if mode == "form_closed":
                return httpx.Response(410)
            if mode == "form_hold":
                return httpx.Response(429)
            return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                                  headers={"Content-Type":"text/html"})

        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS disabled")), patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")):
            report = run(source, OnceTransport(httpx.MockTransport(handle)), clock=lambda: NOW)
        self.assertEqual(len(calls), sum(report[k] for k in ("index_requests","detail_requests","form_requests")))
        self.assertNotIn("Synthetic", json.dumps(report))
        self.assertEqual(validate(source, 0 if report["status"]=="complete" else 3, report), report)
        return report

    def test_both_sources(self):
        for source in ("yubhub", "pegel"):
            report = self.exercise(source)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["detail_requests"], 4)
            self.assertEqual(report["strong_detail_matches"], 2)
            self.assertEqual(report["visible_exact_forms"], 2)
            self.assertEqual(report["index_dispositions"], {"detail_cap_unattempted": 2})
            self.assertEqual(report["detail_dispositions"], {"strong": 2, "stale_over_72h": 1, "closed_at_employer": 1})
            self.assertEqual(report["form_dispositions"], {"visible": 2})

    def test_index_and_employer_hold(self):
        for source in ("yubhub", "pegel"):
            report = self.exercise(source, "index_hold")
            self.assertEqual(report["detail_requests"], 0)
            forged = self.exercise(source)
            forged["status"] = "index_held"
            with self.assertRaises(ValueError):
                validate(source, 3, forged)
            report = self.exercise(source, "detail_hold")
            self.assertEqual(report["detail_requests"], 1)
            self.assertEqual(report["form_requests"], 0)

    def test_forged_execution_stage_held(self):
        for source in ("yubhub", "pegel"):
            report = self.exercise(source)
            partial = {**report, "status": "execution_held", "index_dispositions": {"unexamined": 2}}
            self.assertEqual(validate(source, 3, partial), partial)
            for changes in ({"index_requests": 0}, {"raw_count_known": False, "raw_records": 0},
                            {"raw_records": 1}, {"detail_requests": 1, "strong_detail_matches": 1,
                                               "visible_exact_forms": 1}):
                with self.assertRaises(ValueError):
                    validate(source, 3, {**partial, **changes})

    def test_terminal_rate_holds_cannot_impersonate_complete(self):
        for source in ("yubhub", "pegel"):
            for mode, ledger in (("detail_hold", "detail_dispositions"), ("form_hold", "form_dispositions")):
                report = self.exercise(source, mode)
                self.assertEqual(report[ledger]["rate_limited"], 1)
                with self.assertRaises(ValueError):
                    validate(source, 0, {**report, "status": "complete"})

    def test_authoritative_region_rejection(self):
        for source in ("yubhub", "pegel"):
            report = self.exercise(source, "wrong_region", n=2)
            self.assertEqual(report["detail_requests"], 2)
            self.assertEqual(report["strong_detail_matches"], 0)
            self.assertEqual(report["form_requests"], 0)
            self.assertEqual(report["detail_dispositions"], {"brief_region": 2})

    def test_pre_detail_reasons_and_no_raw_summary(self):
        for source in ("yubhub", "pegel"):
            report = self.exercise(source, "pre_detail_hold")
            self.assertEqual(report["detail_requests"], 0)
            self.assertEqual(report["index_dispositions"], {
                "non_object": 1, "nonsoftware_title": 1, "non_remote": 1, "unmapped_url": 1})
            forged = {**report, "index_dispositions": {"synthetic private job title": 4}}
            with self.assertRaises(ValueError):
                validate(source, 0, forged)
            forged = {**report, "index_dispositions": {"non_object": 1}}
            with self.assertRaises(ValueError):
                validate(source, 0, forged)

    def test_overrun_and_form_closed(self):
        for source, n in (("yubhub",11), ("pegel",13)):
            report = self.exercise(source, n=n)
            self.assertEqual(report["status"], "record_overrun")
            self.assertEqual(report["detail_requests"], 0)
            self.assertEqual(report["raw_records"], n)
            report = self.exercise(source, "form_closed")
            self.assertEqual(report["strong_detail_matches"], 0)
            self.assertEqual(report["form_requests"], 2)
            self.assertEqual(report["form_dispositions"], {"closed": 2})
            report = self.exercise(source, "form_hold")
            self.assertEqual(report["status"], "form_held")
            self.assertEqual(report["form_requests"], 1)


if __name__ == "__main__":
    unittest.main()
