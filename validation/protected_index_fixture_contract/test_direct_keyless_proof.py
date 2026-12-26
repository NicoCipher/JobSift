import json
import socket
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx

from validation.protected_index_fixture_contract.direct_keyless_proof import OnceTransport, run
from validation.protected_index_fixture_contract.validate_keyless_summary import validate

NOW = datetime(2026, 12, 25, 8, tzinfo=UTC)


class ProofTests(unittest.TestCase):
    def exercise(self, source, mode="normal", n=6, *, ambiguous_rows=False, allow_ambiguous=False):
        calls = []
        is_yub = source in {"yubhub", "yubhub_gb"}
        is_gb = source == "yubhub_gb"
        native_country = "gb" if is_gb else "us" if is_yub else "de"
        def row(i):
            url = f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+i}-software-role"
            if is_yub:
                return {"id": str(i), "title": "Senior Software Engineer", "company": "Synthetic",
                        "location": "Remote, United Kingdom" if is_gb else "Remote, United States", "work_arrangement": "remote",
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
                if ambiguous_rows:
                    self.assertIn(source, {"pegel", "pegel_ambiguous_proof"})
                    hints = (None, "berlin-or-remote", None, None, "hybrid", "onsite")
                    rows = [{**r, "remoteModeTier": hints[i % len(hints)]} for i, r in enumerate(rows)]
                    if mode == "unproven_aliases":
                        hints = ("HYBRID", "on-site", "not-remote", "remote", " Berlin-or-remote ",
                                 {"mode": "remote"}, ["remote"], 1, False, "arbitrary")
                        rows = [{**row(i), "remoteModeTier": hint} for i, hint in enumerate(hints)]
                    if mode.startswith("remote_conflict"):
                        hint = "hybrid" if "hybrid" in mode else {"mode": "remote"} if "nested" in mode else "HYBRID"
                        rows = [rows[0], {**rows[0], "id": "another", "remoteModeTier": hint}]
                        if mode.endswith("reverse"):
                            rows.reverse()
                    if mode == "conflicting":
                        rows = [rows[0], {**rows[0], "id": "another", "company": {"name": "Other"}}]
                if mode == "pre_detail_hold":
                    remote = "work_arrangement" if is_yub else "remoteModeTier"
                    rows = [None, {"title": "Sales"}, {**row(1), remote: "hybrid"},
                            {**row(2), "source_url" if is_yub else "atsUrl": "https://example.invalid/post"}]
                if is_yub:
                    self.assertEqual(dict(request.url.params), {"q":"software engineer", "arrangement":"remote",
                        "country":"GB" if is_gb else "US", "page":"1", "perPage":"10"})
                    return httpx.Response(200, json={"data": {"jobs": rows}})
                self.assertEqual(request.url.params["pageSize"], "12")
                return httpx.Response(200, json={"data": rows, "publicationEligibilityVersion": 1,
                    "pagination": {"page": 1, "pageSize": 12, "totalCount": len(rows), "totalPages": 1}})
            if request.url.host == "api.smartrecruiters.com":
                if mode == "detail_hold":
                    return httpx.Response(429)
                i = int(request.url.path.split("/")[-1]) - 700000000000
                if i == 3:
                    return httpx.Response(410)
                canonical = f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+i}-software-role"
                return httpx.Response(200, json={
                    "id": str(700000000000+i), "name": "Sales Engineer" if mode == "wrong_role" else "Senior Software Engineer", "active": True,
                    "releasedDate": None if mode == "no_date" else (NOW-timedelta(hours=80 if i == 2 else 2)).isoformat(),
                    "postingUrl": canonical, "applyUrl": canonical+"/apply",
                    "company": {"identifier": "Synthetic","name": "Synthetic"},
                    "location": {"country": ("de" if is_yub else "us") if mode == "wrong_region" else
                                 "us" if mode == "wrong_us" else native_country, "remote": mode != "wrong_remote","city":"Remote"},
                    "jobAd": {"sections": {"jobDescription": {"text":"Remote software engineer role"}}}})
            self.assertEqual(request.url.host, "jobs.smartrecruiters.com")
            if mode == "form_closed":
                return httpx.Response(410)
            if mode == "form_hold":
                return httpx.Response(429)
            return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                                  headers={"Content-Type":"text/html"})

        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS disabled")), patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")):
            report = run(source, OnceTransport(httpx.MockTransport(handle)), clock=lambda: NOW,
                         allow_ambiguous_pegel=allow_ambiguous)
        self.assertEqual(len(calls), sum(report[k] for k in ("index_requests","detail_requests","form_requests")))
        self.assertNotIn("Synthetic", json.dumps(report))
        self.assertEqual(validate(source, 0 if report["status"]=="complete" else 3, report,
                                  expected_mode="pegel_ambiguous_fixture" if allow_ambiguous else None), report)
        return report

    def test_both_sources(self):
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
            report = self.exercise(source)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["detail_requests"], 4)
            self.assertEqual(report["strong_detail_matches"], 2)
            self.assertEqual(report["visible_exact_forms"], 2)
            self.assertEqual(report["index_dispositions"], {"detail_cap_unattempted": 2})
            self.assertEqual(report["detail_dispositions"], {"strong": 2, "stale_over_72h": 1, "closed_at_employer": 1})
            self.assertEqual(report["form_dispositions"], {"visible": 2})
            self.assertEqual((report["ambiguous_detail_attempts"], report["ambiguous_visible_forms"]), (0, 0))

    def test_index_and_employer_hold(self):
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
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
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
            report = self.exercise(source)
            partial = {**report, "status": "execution_held", "index_dispositions": {"unexamined": 2}}
            self.assertEqual(validate(source, 3, partial), partial)
            for changes in ({"index_requests": 0}, {"raw_count_known": False, "raw_records": 0},
                            {"raw_records": 1}, {"detail_requests": 1, "strong_detail_matches": 1,
                                               "visible_exact_forms": 1}):
                with self.assertRaises(ValueError):
                    validate(source, 3, {**partial, **changes})

    def test_only_ambiguous_exact_pegel_fixture_can_reach_detail(self):
        old = self.exercise("pegel", ambiguous_rows=True)
        self.assertEqual(old["detail_requests"], 0)
        self.assertEqual(old["index_dispositions"], {"deferred_remote_hint_unproven": 4, "non_remote": 2})
        new = self.exercise("pegel", ambiguous_rows=True, allow_ambiguous=True)
        self.assertEqual(new["detail_requests"], 4)
        self.assertEqual(new["ambiguous_detail_attempts"], 4)
        self.assertEqual(new["strong_detail_matches"], 2)
        self.assertEqual(new["ambiguous_visible_forms"], 2)
        self.assertEqual(new["detail_dispositions"], {"strong": 2, "stale_over_72h": 1, "closed_at_employer": 1})
        self.assertEqual(new["index_dispositions"], {"non_remote": 2})
        self.assertEqual(new["form_requests"], 2)
        with self.assertRaises(ValueError):
            validate("pegel", 0, new)
        with self.assertRaises(ValueError):
            validate("pegel", 0, {**new, "mode": "standard"})
        with self.assertRaises(ValueError):
            validate("pegel", 0, {**new, "mode": "standard"}, expected_mode="pegel_ambiguous_fixture")

    def test_ambiguous_requires_all_authoritative_controls(self):
        for mode in ("wrong_region", "wrong_role", "wrong_remote", "no_date", "form_closed"):
            report = self.exercise("pegel", mode, n=2, ambiguous_rows=True, allow_ambiguous=True)
            self.assertEqual(report["ambiguous_detail_attempts"], 2, mode)
            self.assertEqual(report["ambiguous_visible_forms"], 0, mode)
        report = self.exercise("pegel", "conflicting", n=2, ambiguous_rows=True, allow_ambiguous=True)
        self.assertEqual(report["detail_requests"], 0)
        self.assertEqual(report["index_dispositions"], {"deferred_conflicting_employer_hint": 1, "duplicate": 1})
        blocked = self.exercise("pegel", "unproven_aliases", ambiguous_rows=True, allow_ambiguous=True)
        self.assertEqual(blocked["detail_requests"], 0)
        self.assertEqual(blocked["ambiguous_detail_attempts"], 0)
        self.assertEqual(blocked["form_requests"], 0)
        self.assertEqual(blocked["index_dispositions"], {"deferred_remote_hint_unproven": 10})
        for suffix in ("hybrid", "hybrid_reverse", "alias", "alias_reverse", "nested", "nested_reverse"):
            report = self.exercise("pegel", "remote_conflict_" + suffix, n=2, ambiguous_rows=True, allow_ambiguous=True)
            self.assertEqual(report["detail_requests"], 0, suffix)
            self.assertEqual(report["index_dispositions"], {"deferred_conflicting_remote_hint": 1, "duplicate": 1})
        with self.assertRaises(ValueError):
            self.exercise("yubhub", allow_ambiguous=True)
        with httpx.HTTPTransport(trust_env=False) as real:
            with self.assertRaises(ValueError):
                run("pegel", OnceTransport(real), allow_ambiguous_pegel=True)

    def test_terminal_rate_holds_cannot_impersonate_complete(self):
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
            for mode, ledger in (("detail_hold", "detail_dispositions"), ("form_hold", "form_dispositions")):
                report = self.exercise(source, mode)
                self.assertEqual(report[ledger]["rate_limited"], 1)
                with self.assertRaises(ValueError):
                    validate(source, 0, {**report, "status": "complete"})

    def test_authoritative_region_rejection(self):
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
            report = self.exercise(source, "wrong_region", n=2)
            self.assertEqual(report["detail_requests"], 2)
            self.assertEqual(report["strong_detail_matches"], 0)
            self.assertEqual(report["form_requests"], 0)
            self.assertEqual(report["detail_dispositions"], {"brief_region": 2})

    def test_gb_hint_cannot_admit_native_us_or_other_europe(self):
        for mode in ("wrong_us", "wrong_region"):
            report = self.exercise("yubhub_gb", mode, n=2)
            self.assertEqual(report["detail_dispositions"], {"brief_region": 2})
            self.assertEqual(report["form_requests"], 0)
        gb = self.exercise("yubhub_gb")
        with self.assertRaises(ValueError):
            validate("yubhub", 0, gb)

    def test_fixed_hosted_ambiguous_operation_matches_fixture_not_standard(self):
        hosted = self.exercise("pegel_ambiguous_proof", ambiguous_rows=True)
        fixture = self.exercise("pegel", ambiguous_rows=True, allow_ambiguous=True)
        self.assertEqual(hosted, {**fixture, "source": "pegel_ambiguous_proof", "mode": "pegel_ambiguous_proof"})
        self.assertEqual(hosted["ambiguous_detail_attempts"], 4)
        self.assertEqual(hosted["ambiguous_visible_forms"], 2)
        with self.assertRaises(ValueError):
            validate("pegel", 0, hosted)
        with self.assertRaises(ValueError):
            validate("pegel_ambiguous_proof", 0, {**hosted, "mode": "pegel_ambiguous_fixture"})
        with self.assertRaises(ValueError):
            self.exercise("pegel_ambiguous_proof", allow_ambiguous=True)
        for suffix in ("hybrid", "hybrid_reverse", "alias", "alias_reverse", "nested", "nested_reverse"):
            result = self.exercise("pegel_ambiguous_proof", "remote_conflict_" + suffix, n=2, ambiguous_rows=True)
            self.assertEqual(result["detail_requests"], 0, suffix)
            self.assertEqual(result["index_dispositions"], {"deferred_conflicting_remote_hint": 1, "duplicate": 1})
        for mode in ("wrong_region", "wrong_role", "wrong_remote", "no_date", "form_closed"):
            result = self.exercise("pegel_ambiguous_proof", mode, n=2, ambiguous_rows=True)
            self.assertEqual(result["ambiguous_visible_forms"], 0, mode)

    def test_workflow_fixed_source_and_exact_branch_preflight(self):
        workflow = Path(".github/workflows/review-source-search.yml").read_text()
        branch = "refs/heads/diagnostic/keyless-employer-proof-once-dec25"
        expected = ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof")
        self.assertIn("default: none", workflow)
        self.assertEqual(workflow.count('^(yubhub|yubhub_gb|pegel|pegel_ambiguous_proof)$'), 2)
        for operation in expected:
            self.assertIn("inputs.proof_source == '" + operation + "'", workflow)
        # Execute only the first gate's actual shell body, never setup or driver.
        block = workflow.split("      - name: Check isolated context", 1)[1].split("      - uses:", 1)[0]
        gate = "\n".join(line[10:] for line in block.split("        run: |\n", 1)[1].splitlines() if line)
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "NicoCipher/JobSift",
               "GITHUB_REF": branch, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a"*40,
               "GITHUB_WORKFLOW_SHA": "a"*40, "EXPECTED_SHA": "a"*40, "GITHUB_RUN_ID": "123",
               "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + branch}
        def preflight(**kwargs):
            return subprocess.run(["/bin/bash", "-c", gate], env={**env, **kwargs},
                                  capture_output=True, check=False).returncode
        for operation in expected:
            self.assertEqual(preflight(SOURCE=operation), 0)
        for operation in ("none", "", "pegel_ambiguous_fixture", "yubhub&country=DE"):
            self.assertNotEqual(preflight(SOURCE=operation), 0)
        for key, value in (("GITHUB_SHA", "b"*40), ("EXPECTED_SHA", "0"*40),
                           ("GITHUB_REF", "refs/heads/main"), ("GITHUB_RUN_ATTEMPT", "2"),
                           ("GITHUB_WORKFLOW_REF", "bad"), ("GITHUB_EVENT_NAME", "push")):
            self.assertNotEqual(preflight(SOURCE="yubhub_gb", **{key: value}), 0)

    def test_pre_detail_reasons_and_no_raw_summary(self):
        for source in ("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"):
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
        for source, n in (("yubhub",11), ("yubhub_gb",11), ("pegel",13), ("pegel_ambiguous_proof",13)):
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
