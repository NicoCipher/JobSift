"""Actual shared HCL verifier and runner budget controls, local synthetic IO only."""
import os
import socket
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from job_scout.headcountlabs import (
    HeadcountLabsDiscovery,
    extract_headcountlabs_lead,
    load_us_brief,
)
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    _prioritize_admitted_core_hints,
    persist_admitted_verified_leads,
)
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.source_discovery import candidate_from_url, run_once
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 26, 8, tzinfo=UTC)
FRESH = (NOW - timedelta(hours=2)).isoformat()
BRIEF = load_us_brief()
APPROVED = {"greenhouse:fictional": "Synthetic"}


def vacancy(i, board="fictional"):
    return f"https://job-boards.greenhouse.io/{board}/jobs/{i}"


def index_record(i, board="fictional", record_id=None):
    url = vacancy(i, board)
    return {
        "job_id": record_id or str(i),
        "employer_name": {"state": "known", "value": "Synthetic"},
        "title": {"state": "known", "value": "Senior Software Engineer"},
        "work_arrangement": {"state": "known", "value": "remote"},
        "locations": [{"state": "known", "value": {"country": "US"}}],
        "currentness": "current", "stale": False,
        "postings": [{"source": "greenhouse", "source_posting_id": str(i),
                      "posting_status": "listed",
                      "posting_url": {"state": "known", "value": url},
                      "application_url": {"state": "known", "value": url},
                      "source_posted_at": FRESH,
                      "latest_application_check": {"result": "available", "checked_at": NOW.isoformat()}}],
    }


def lead(i, board="fictional", record_id=None):
    return extract_headcountlabs_lead(index_record(i, board, record_id),
                                     region="us", allowed_countries={"US"}, brief=BRIEF)


def employer_response(i, board="fictional"):
    return httpx.Response(200, json={"id": i, "title": "Senior Software Engineer",
        "absolute_url": vacancy(i, board), "location": {"name": "Remote, United States"},
        "content": "<p>Remote software engineer role.</p>", "first_published": FRESH})


class CoreCap(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.calls = []
        self.addCleanup(patch.stopall)
        patch.object(socket.socket, "connect", side_effect=AssertionError("network denied")).start()
        patch.object(socket.socket, "connect_ex", side_effect=AssertionError("network denied")).start()
        patch.object(socket, "create_connection", side_effect=AssertionError("network denied")).start()
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS denied")).start()
        patch.dict(os.environ, {"JOBSIFT_PERSISTENCE_BACKEND": "sqlite",
                                "JOBSIFT_SHARED_INDEX_GUARD": "false",
                                "TURSO_DATABASE_URL": "", "TURSO_AUTH_TOKEN": ""}).start()

    def wire(self, request):
        self.calls.append(request.url.path)
        return employer_response(int(request.url.path.rsplit("/", 1)[1]))

    def route(self, client, repo, leads, **kwargs):
        return persist_admitted_verified_leads(
            leads, repository=repo, brief=BRIEF, now=NOW, client=client,
            approved_companies=APPROVED, track_retry_leads=True, **kwargs)

    def test_zero_one_and_legacy_core_budget(self):
        for cap, expected in ((0, 0), (1, 1), (None, 2)):
            with self.subTest(cap=cap):
                self.calls.clear()
                repo = SQLiteRepository(self.path / f"cap-{cap}.sqlite")
                with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
                    result = self.route(client, repo, [lead(1), lead(2)],
                        **({"core_remaining_requests": cap} if cap is not None else {}))
                self.assertEqual(len(self.calls), expected)
                self.assertEqual(result["employer_requests_sent"], expected)
                self.assertEqual(result["persisted_jobs"], expected)
                self.assertEqual(result.get("retry_required", 0), 2 - expected)
                self.assertEqual(len(result["_retry_lead_keys"]), 2 - expected)

    def test_duplicate_cache_and_unknown_do_not_spend_again(self):
        repo = SQLiteRepository(self.path / "cache.sqlite")
        state = DirectVerificationRunState()
        with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
            first = self.route(client, repo, [lead(1), lead(1, record_id="duplicate"), lead(2)],
                               core_remaining_requests=1, direct_verification_state=state)
            self.assertEqual((first["employer_requests_sent"], first["persisted_jobs"]), (1, 1))
            self.assertEqual(first["duplicate_leads"], 1)
            replay = self.route(client, repo, [lead(1)], core_remaining_requests=0,
                                 direct_verification_state=state)
            self.assertEqual((replay["employer_requests_sent"], replay["persisted_jobs"]), (0, 0))
            self.assertEqual(len(self.calls), 1)
        state = DirectVerificationRunState()
        def unknown(request):
            self.calls.append(request.url.path)
            raise httpx.ReadTimeout("synthetic unknown", request=request)
        self.calls.clear()
        with httpx.Client(transport=httpx.MockTransport(unknown), trust_env=False) as client:
            result = self.route(client, repo, [lead(3), lead(4)], core_remaining_requests=1,
                                direct_verification_state=state)
            self.assertEqual((result["employer_requests_sent"], result["persisted_jobs"]), (1, 0))
            self.assertEqual(result["retry_required"], 2)
        with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
            result = self.route(client, repo, [lead(3), lead(4)], core_remaining_requests=1,
                                direct_verification_state=state)
        self.assertEqual((result["employer_requests_sent"], result["persisted_jobs"]), (1, 1))
        self.assertEqual(self.calls, ["/v1/boards/fictional/jobs/3", "/v1/boards/fictional/jobs/4"])

    def test_freshness_priority_uses_same_core_cap_and_native_proof(self):
        combined = index_record(1)
        old_date = (NOW - timedelta(hours=80)).isoformat()
        combined["job_updated_at"] = NOW.isoformat()
        combined["postings"][0]["source_posted_at"] = old_date
        # A new sibling's publication hint and a recent combined update
        # must not raise the priority of the exact selected older posting.
        combined["postings"].append(index_record(99, "otherboard")["postings"][0])
        old = extract_headcountlabs_lead(combined, region="us", allowed_countries={"US"}, brief=BRIEF)
        recent = lead(2)
        self.assertEqual(old.provider_posting_id, "1")
        self.assertEqual(old.source_posting_evidence["source_posted_at"], old_date)
        repo = SQLiteRepository(self.path / "rank.sqlite")
        with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
            result = self.route(client, repo, [old, recent], core_remaining_requests=1)
        self.assertEqual(self.calls, ["/v1/boards/fictional/jobs/2"])
        self.assertEqual((result["employer_requests_sent"], result["persisted_jobs"], result["retry_required"]), (1, 1, 1))
        self.calls.clear()
        def stale_wire(request):
            self.calls.append(request.url.path)
            r = employer_response(2).json()
            r["first_published"] = (NOW - timedelta(hours=80)).isoformat()
            return httpx.Response(200, json=r)
        repo = SQLiteRepository(self.path / "rank-stale.sqlite")
        with httpx.Client(transport=httpx.MockTransport(stale_wire), trust_env=False) as client:
            result = self.route(client, repo, [old, recent], core_remaining_requests=1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["persisted_jobs"], 0)

    def test_priority_keeps_duplicate_and_other_route_order(self):
        first, duplicate, fresh = lead(1), lead(1, record_id="duplicate"), lead(2)
        old = replace(duplicate, source_posting_evidence={**duplicate.source_posting_evidence,
                      "source_posted_at": (NOW - timedelta(hours=80)).isoformat()})
        unadmitted = lead(3, "otherboard")
        unknown = replace(lead(4), source_posting_evidence={})
        rows = _prioritize_admitted_core_hints([first, unadmitted, old, unknown, fresh], NOW, APPROVED)
        self.assertEqual([row.job_id for row in rows], [fresh.job_id, unadmitted.job_id, unknown.job_id, first.job_id, old.job_id])
        self.assertIs(rows[1], unadmitted)
        self.assertEqual(len(rows), 5)

    def test_workday_priority_binds_exact_path_not_requisition(self):
        base = lead(1)
        target = "workday:synthetic"
        def workday(record_id, req_id, path, hint):
            return replace(base, job_id=record_id, source_platform="workday", provider_posting_id=req_id,
                external_path=path, ats_candidate={"source": "workday", "target_identity": target,
                    "coordinates": {"tenant": "synthetic", "site": "External"}},
                source_posting_evidence={"source_posted_at": hint})
        old = (NOW - timedelta(hours=80)).isoformat()
        first = workday("first", "R1", "/job/a", FRESH)
        duplicate = workday("duplicate", "R2", "/job/a", old)
        new_path = workday("new_path", "R1", "/job/b", FRESH)
        omitted_req = workday("omitted", None, "/job/a", FRESH)
        missing_path = workday("missing_path", "R9", None, FRESH)
        ordered = _prioritize_admitted_core_hints([first, missing_path, duplicate, new_path, omitted_req], NOW, {target: "Synthetic"})
        self.assertEqual([row.job_id for row in ordered], ["new_path", "missing_path", "first", "duplicate", "omitted"])
        self.assertIs(ordered[1], missing_path)

    def test_existing_scoped_core_limit_still_wins(self):
        # Core-only call exercises the old scoped limit without constructing
        # a real optional provider grant or authorizing any source.
        for core, scope, expected in ((None, 1, 1), (2, 1, 1), (0, 1, 0), (1, 0, 0)):
            with self.subTest(core=core, scope=scope):
                self.calls.clear()
                repo = SQLiteRepository(self.path / f"scoped-{core}-{scope}.sqlite")
                with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
                    result = self.route(client, repo, [lead(1), lead(2)],
                        teamtailor_preparation=SimpleNamespace(providers={}),
                        ashby_remaining_requests=scope, core_remaining_requests=core)
                self.assertEqual(len(self.calls), expected)
                self.assertEqual(result["employer_requests_sent"], expected)

    def test_invalid_explicit_budget_holds_before_request(self):
        repo = SQLiteRepository(self.path / "invalid.sqlite")
        with httpx.Client(transport=httpx.MockTransport(self.wire), trust_env=False) as client:
            for value in (-1, True, 1.0, "1"):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "core employer request allowance"):
                    self.route(client, repo, [lead(1)], core_remaining_requests=value)
        self.assertEqual(self.calls, [])

    def test_runner_direct_and_new_admission_share_one_core_get(self):
        registry = self.path / "registry.json"
        registry.write_text(ProductionSourceRegistry(
            registry_id="synthetic", target_universe_git_blob_sha="a"*40,
            health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
            target_counts_by_source={"greenhouse": 1}, targets=[ProductionTarget(
                source="greenhouse", target_identity="greenhouse:fictional",
                coordinates={"board": "fictional"}, company_hint="Synthetic",
            )]).model_dump_json())
        # Deliberately oversupply the *caller* with two admitted leads and a
        # newly admitted lead. The independent direct-GET cap must still hold.
        class SyntheticIndex:
            def __init__(self, client, store, **kw):
                self.store, self.handle = store, kw["lead_handler"]
            def discover(self, **kw):
                self.store.observe_candidate(**candidate_from_url(vacancy(3, "newboard")),
                    discovery_source="synthetic", crawl_id="synthetic", query_id="synthetic",
                    captured_at="20261226080000", discovered_url=vacancy(3, "newboard"), observed_at=NOW)
                self.store.observe_candidate(**candidate_from_url(vacancy(4, "otherboard")),
                    discovery_source="synthetic", crawl_id="synthetic", query_id="synthetic",
                    captured_at="20261226080000", discovered_url=vacancy(4, "otherboard"), observed_at=NOW)
                result = self.handle([lead(1), lead(2), lead(3, "newboard")], BRIEF, NOW)
                result.pop("_retry_lead_keys", None)
                return {"status": "partial", **result}
        def wire(request):
            self.calls.append(request.url.path)
            if request.url.path == "/v1/boards/newboard/jobs":
                return httpx.Response(200, json={"jobs": [{"id": 3}]})
            if request.url.path == "/v1/boards/otherboard/jobs":
                return httpx.Response(200, json={"jobs": [{"id": 4}]})
            if request.url.path.endswith("/jobs/1"):
                return employer_response(1)
            if request.url.path.endswith("/jobs/2"):
                return employer_response(2)
            if request.url.path.endswith("/jobs/3"):
                return employer_response(3, "newboard")
            raise AssertionError("unexpected synthetic route")
        original = httpx.Client
        with patch("job_scout.source_discovery.httpx.Client",
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(wire), trust_env=False, **kw)):
            report = run_once(database=self.path/"runner.sqlite", base_registry_path=registry,
                output=self.path/"report.json", now=NOW, max_health_checks=4,
                enable_headcountlabs=True, ordinary_runtime_budget_seconds=1200,
                discovery_factory=lambda *a, **k: SimpleNamespace(discover=lambda **kw: {"queries_failed": 0}),
                headcountlabs_factory=SyntheticIndex)
        hcl = report["headcountlabs"]
        self.assertEqual((hcl["employer_requests_sent"], hcl["persisted_jobs"]), (1, 1))
        self.assertEqual(hcl["post_admission_verification"]["employer_requests_sent"], 0)
        self.assertEqual(hcl["newly_admitted_verification_pending"], 1)
        self.assertEqual(report["health"]["newly_admitted"], 2)
        self.assertEqual(report["health"]["selected"], 2)
        self.assertEqual(report["health"]["checked"], 2)
        self.assertEqual(report["health"]["deferred_due_to_runtime"], 0)
        self.assertEqual(self.calls, [
            "/v1/boards/fictional/jobs/1", "/v1/boards/newboard/jobs", "/v1/boards/otherboard/jobs",
        ])


    def test_native_hcl_missing_cursor_cannot_refund_direct_requests(self):
        registry = self.path / "registry-stopped.json"
        registry.write_text(ProductionSourceRegistry(
            registry_id="synthetic", target_universe_git_blob_sha="a"*40,
            health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
            target_counts_by_source={"greenhouse": 1}, targets=[ProductionTarget(
                source="greenhouse", target_identity="greenhouse:fictional",
                coordinates={"board": "fictional"}, company_hint="Synthetic",
            )]).model_dump_json())
        rows = [index_record(1), index_record(3, "newboard")]
        index_calls = []
        def wire(request):
            if request.url.host == "api.headcountlabs.com":
                index_calls.append(request.url.path)
                if request.url.path == "/v1/usage/analytics":
                    return httpx.Response(200, json={"data": []})
                if request.url.path == "/v1/jobs/count":
                    return httpx.Response(200, json={"count": 2})
                if request.url.path == "/v1/jobs":
                    self.assertEqual(request.url.params["limit"], "2")
                    # The real HCL ingests/handles this page, then discovers
                    # its continuation is malformed. Its returned stopped
                    # regional summary drops handler request totals.
                    return httpx.Response(200, json={"data": rows, "has_more": True},
                                          headers={"X-Data-Records-Charged": "2"})
                self.fail("unexpected synthetic index route")
            self.calls.append(request.url.path)
            if request.url.path == "/v1/boards/newboard/jobs":
                return httpx.Response(200, json={"jobs": [{"id": 3}]})
            if request.url.path.endswith("/jobs/1"):
                return employer_response(1)
            if request.url.path.endswith("/jobs/3"):
                return employer_response(3, "newboard")
            self.fail("unexpected synthetic employer route")
        stopped_reports = []
        class ObservedHeadcount(HeadcountLabsDiscovery):
            def discover(self, **kw):
                result = super().discover(**kw)
                stopped_reports.append(dict(result))
                return result
        def actual_hcl(*args, **kw):
            # A synthetic independent index ceiling of two records exercises
            # the intended one-employer-GET cap; no production cap is altered.
            return ObservedHeadcount(*args, **{**kw, "max_records_per_run": 2,
                                                "delay_seconds": 0})
        original = httpx.Client
        with (patch.dict(os.environ, {"HEADCOUNTLABS_API_KEY": "jc_live_test"}),
              patch("job_scout.source_discovery.httpx.Client",
                    side_effect=lambda **kw: original(transport=httpx.MockTransport(wire), trust_env=False, **kw))):
            report = run_once(database=self.path/"stopped.sqlite", base_registry_path=registry,
                output=self.path/"stopped-report.json", now=NOW, max_health_checks=4,
                enable_headcountlabs=True,
                discovery_factory=lambda *a, **k: SimpleNamespace(discover=lambda **kw: {"queries_failed": 0}),
                headcountlabs_factory=actual_hcl)
        self.assertEqual(index_calls, ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"])
        self.assertEqual(len(stopped_reports), 1)
        self.assertIn(stopped_reports[0]["status"], {"stopped", "partial"})
        self.assertEqual(stopped_reports[0]["employer_requests_sent"], 0)
        self.assertEqual(self.calls, ["/v1/boards/fictional/jobs/1", "/v1/boards/newboard/jobs"])
        self.assertEqual(report["headcountlabs"]["employer_requests_sent"], 1)
        self.assertEqual(report["headcountlabs"]["post_admission_verification"]["employer_requests_sent"], 0)
        self.assertEqual(report["headcountlabs"]["newly_admitted_verification_pending"], 1)
