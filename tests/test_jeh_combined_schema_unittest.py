"""Socket/DNS-denied synthetic combined feed and schema contract."""
import json
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from validation.protected_index_fixture_contract import jeh_combined_schema as probe
from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_feed_once as feed

NOW = datetime.now(UTC)
SLUG = "synthetic-private-engineering"
PAGE = f"https://jobseveryhour.com/job/{SLUG}/"
CANARY = "private-value-never-public"
SESSION = "private-session"


def rpc(id, result):
    return {"jsonrpc": "2.0", "id": id, "result": result}


def schema():
    return {"tools": [{"name": "get_job", "inputSchema": {
        "type": "object", "properties": {"job": {"type": "string"}},
        "required": ["job"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True}}]}


class Combined(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        claim = self.path / feed.CLAIM_FILE
        claim.write_text(json.dumps({
            "version": "jeh-one-shot-feed-v1", "feed": feed.FEED,
            "claim_id": str(uuid4()), "issued_at": NOW.isoformat(),
            "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
        }))
        claim.chmod(0o600)
        self.feed_calls = []
        self.mcp_calls = []
        self.addCleanup(patch.stopall)
        patch.object(socket, "socket", side_effect=AssertionError("network denied")).start()
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS denied")).start()

    def run_combined(self, *, session=None, call=False, rows=None, bad_step=None, sse=False, enabled=True, feed_override=None):
        if rows is None:
            rows = [{"id": SLUG, "url": PAGE, "title": CANARY}]
        def read_feed(request):
            self.feed_calls.append(request)
            self.assertEqual((request.method, str(request.url)), ("GET", feed.FEED))
            if feed_override is not None:
                return feed_override(request)
            return httpx.Response(200, json={"jobs": rows})

        def mcp(request):
            self.mcp_calls.append(request)
            self.assertEqual(str(request.url), probe.ENDPOINT)
            step = len(self.mcp_calls)
            if bad_step is not None and step == bad_step[0]:
                return bad_step[1](request)
            if request.method == "DELETE":
                self.assertEqual(request.headers["Mcp-Session-Id"], session)
                return httpx.Response(204)
            obj = json.loads(request.content)
            if obj["method"] == "notifications/initialized":
                return httpx.Response(202)
            if obj["method"] == "initialize":
                value = rpc(1, {"protocolVersion": probe.PROTOCOL, "capabilities": {"tools": {}},
                                "serverInfo": {"name": "fixture", "version": "1"},
                                "instructions": CANARY})
            elif obj["method"] == "tools/list":
                value = rpc(2, schema())
            else:
                self.assertEqual(obj["method"], "tools/call")
                self.assertEqual(obj["params"], {"name": "get_job", "arguments": {"job": PAGE}})
                value = rpc(3, {"content": [{"type": "text", "text": CANARY}],
                                "structuredContent": {"unknown": CANARY, "nested": {"url": PAGE}}})
            header = {"Content-Type": "text/event-stream" if sse else "application/json"}
            if session is not None and step == 1:
                header["Mcp-Session-Id"] = session
            raw = json.dumps(value).encode()
            if sse:
                raw = b"data: " + raw + b"\n\n"
            return httpx.Response(200, headers=header, content=raw)
        summary = probe.combined_fixture(httpx.MockTransport(read_feed), httpx.MockTransport(mcp),
                                        claim_dir=self.path, now=NOW, enabled=enabled, call_get_job=call)
        self.assertNotIn(SLUG, json.dumps(summary))
        self.assertNotIn(CANARY, json.dumps(summary))
        self.assertNotIn(SESSION, json.dumps(summary))
        self.assertEqual(summary["employer_requests"], 0)
        self.assertEqual(summary["index_requests"], len(self.feed_calls))
        self.assertEqual(summary["mcp_requests"], len(self.mcp_calls))
        return summary

    def test_sessionless_schema(self):
        summary = self.run_combined()
        self.assertEqual(summary["status"], "schema_observed")
        self.assertEqual((len(self.feed_calls),len(self.mcp_calls)), (1,3))
        self.assertEqual(summary["raw_records"],1)
        self.assertIsNone(summary["record_cap"])

    def test_session_schema_cleanup(self):
        summary = self.run_combined(session=SESSION)
        self.assertEqual(summary["status"], "schema_observed")
        self.assertEqual(len(self.mcp_calls),4)

    def test_sse(self):
        self.assertEqual(self.run_combined(sse=True)["status"],"schema_observed")

    def test_optional_synthetic_call_only(self):
        summary = self.run_combined(call=True, session=SESSION)
        self.assertEqual(summary["status"],"structured_observed")
        self.assertEqual(len(self.mcp_calls),5)
        self.assertEqual(summary["field_type_counts"],{"object":1,"string":1})

    def test_coordinate_observation_exact_identity_and_no_plaintext(self):
        candidate = "https://jobs.lever.co/synthetic/5f9c09f6-30b6-4b0d-b3ed-76cd01da73bd"
        for values, expected, count in (
            ({"unknown-key-one": PAGE, "unknown-key-two": candidate}, "one_literal_candidate_and_listing_echo", 1),
            ({"x": PAGE, "y": candidate, "z": candidate}, "coordinate_evidence_held", 2),
            ({"x": PAGE, "y": candidate, "z": "https://job-boards.greenhouse.io/fixture/jobs/111"}, "coordinate_evidence_held", 2),
            ({"x": PAGE, "y": candidate + "?token=private"}, "coordinate_evidence_held", 0),
            ({"x": PAGE + "?wrong=1", "y": candidate}, "coordinate_evidence_held", 1),
            ({"x": SLUG, "y": candidate}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": {"nested": candidate}}, "coordinate_evidence_held", 0),
            ({"x": PAGE, "y": candidate, "z": ["https://job-boards.greenhouse.io/fixture/jobs/111"]}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": "https://jobs.lever.co@foreign.invalid/synthetic/5f9c09f6-30b6-4b0d-b3ed-76cd01da73bd"}, "coordinate_evidence_held", 0),
            ({"x": PAGE, "y": candidate.replace("/synthetic/", "/synthetic%2F")}, "coordinate_evidence_held", 0),
            ({"x": PAGE, "y": candidate, "z": "https://external.invalid/"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "https%3A%2F%2Fjobs.lever.co%2Ffixture%2F00000000-0000-4000-8000-000000000001"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "ftp://foreign.invalid/foo"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "www.foreign.invalid/foo"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "foreign.invalid/foo"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "https&colon;&sol;&sol;foreign.invalid/foo"}, "coordinate_evidence_held", 1),
            ({"x": PAGE, "y": candidate, "z": "%2568%2574%2574%2570"}, "coordinate_evidence_held", 1),
        ):
            with self.subTest(expected=expected, count=count):
                status, counts = probe.coordinate_shape(values, {"page_url": PAGE})
                self.assertEqual(status, expected)
                self.assertEqual(dict(counts).get("supported_candidate_fields", 0), count)
                public = json.dumps([status, counts])
                for private in (SLUG, str(candidate), "unknown-key-one", "unknown-key-two", "external.invalid", "token=private"):
                    self.assertNotIn(private, public)

    def test_actual_get_job_coord_count_only(self):
        candidate = "https://jobs.smartrecruiters.com/synthetic/1234-engineer"
        result = self.run_combined(call=True, session=SESSION, bad_step=(4, lambda _: httpx.Response(
            200, json=rpc(3, {"content": [], "structuredContent": {CANARY: PAGE, "observed-key": candidate}}))))
        self.assertEqual((result["index_requests"], result["mcp_requests"], result["employer_requests"]), (1, 5, 0))
        self.assertEqual(result["status"], "structured_observed")
        self.assertEqual(result["coordinate_status"], "one_literal_candidate_and_listing_echo")
        self.assertEqual(result["coordinate_shape_counts"]["smartrecruiters_candidate_fields"], 1)
        self.assertNotIn(candidate, json.dumps(result))
        self.assertNotIn("observed-key", json.dumps(result))

    def test_no_listing_stops_before_mcp(self):
        summary = self.run_combined(rows=[{"id": SLUG, "url": PAGE+"?x=1"}])
        self.assertEqual(summary["status"],"feed_held")
        self.assertEqual(len(self.mcp_calls),0)

    def test_disabled(self):
        self.assertEqual(self.run_combined(enabled=False)["status"],probe.NO_LIVE)
        self.assertEqual(len(self.feed_calls),0)

    def test_wrong_schema_never_calls(self):
        summary = self.run_combined(call=True, bad_step=(3,lambda _:httpx.Response(
            200,json=rpc(2,{"tools":[{"name":"get_job","inputSchema":{"type":"object"}}]}))))
        self.assertEqual(summary["status"],"held")
        self.assertEqual(len(self.mcp_calls),3)

    def test_rate_limit_no_retry(self):
        self.assertEqual(self.run_combined(session=SESSION,bad_step=(3,lambda _:httpx.Response(429)))["status"],"held")
        self.assertEqual(len(self.mcp_calls),3)

    def test_redirect_no_follow(self):
        self.assertEqual(self.run_combined(bad_step=(1,lambda _:httpx.Response(302,headers={"Location":"https://bad.invalid"})))["status"],"held")
        self.assertEqual(len(self.mcp_calls),1)

    def test_oversized_body(self):
        self.assertEqual(self.run_combined(bad_step=(1,lambda _:httpx.Response(200,content=b"x"*(probe.BODY_CAP+1))))["status"],"held")
        self.assertEqual(len(self.mcp_calls),1)

    def test_malformed_json_duplicate(self):
        self.assertEqual(self.run_combined(bad_step=(1,lambda _:httpx.Response(200,headers={"Content-Type":"application/json"},content=b'{"id":1,"id":1}')))["status"],"held")

    def host_env(self, *, operation="schema_only", allowed="false"):
        return {**hosted._STERILE_ENV, "OPERATION": operation, "ALLOW_GET_JOB": allowed,
                "EXPECTED_SHA": "b"*40, "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "NicoCipher/JobSift",
                "GITHUB_REPOSITORY_ID": "1356268330", "GITHUB_REF": hosted.BRANCH,
                "GITHUB_WORKFLOW_REF": hosted.WORKFLOW, "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": "b"*40, "GITHUB_WORKFLOW_SHA": "b"*40, "GITHUB_RUN_ID": "123"}

    def test_hosted_preflight_holds_before_any_transport(self):
        for key,value in (("GITHUB_RUN_ATTEMPT","2"),("EXPECTED_SHA","c"*40),
                          ("GITHUB_REF","refs/heads/main"),("GITHUB_EVENT_NAME","push"),
                          ("GITHUB_REPOSITORY_ID","1"),("GITHUB_WORKFLOW_REF","bad"),
                          ("OPERATION","none"),("ALLOW_GET_JOB","true"),
                          ("UNEXPECTED_SECRET","private")):
            with self.subTest(key=key):
                env=self.host_env()
                env[key]=value
                with self.assertRaises(probe.Held):
                    hosted._run(env,feed_factory=lambda:self.fail("feed"),mcp_factory=lambda:self.fail("mcp"),mode="fixture_only")
        with self.assertRaises(probe.Held):
            hosted.preflight(self.host_env(operation="schema_and_get_job",allowed="false"))

    def test_actual_host_wrapper_mock_and_in_memory(self):
        feed_calls,mcp_calls=[],[]
        def feed_wire(req):
            feed_calls.append(req)
            return httpx.Response(200,json={"jobs":[{"id":SLUG,"url":PAGE,"title":CANARY}]})
        def mcp_wire(req):
            mcp_calls.append(req)
            if req.method=="DELETE":
                return httpx.Response(204)
            value=json.loads(req.content)
            method=value["method"]
            if method=="notifications/initialized":
                return httpx.Response(202)
            if method=="initialize":
                result=rpc(1,{"protocolVersion":probe.PROTOCOL,"capabilities":{"tools":{}},
                              "serverInfo":{"name":"fixture","version":"1"}})
                return httpx.Response(200,headers={"Mcp-Session-Id":SESSION},json=result)
            self.assertEqual(method,"tools/list")
            return httpx.Response(200,json=rpc(2,schema()))
        result=hosted._run(self.host_env(),feed_factory=lambda:httpx.MockTransport(feed_wire),
                           mcp_factory=lambda:httpx.MockTransport(mcp_wire),mode="fixture_only")
        self.assertEqual(result["status"],"schema_observed")
        self.assertEqual((len(feed_calls),len(mcp_calls)),(1,4))
        self.assertEqual(result["raw_records"],1)
        self.assertEqual(result["maximum_mcp_requests"],4)
        self.assertNotIn(SLUG,json.dumps(result))
        self.assertNotIn(CANARY,json.dumps(result))

    def test_in_memory_fixture_does_not_write_retained_file(self):
        self.assertEqual(self.run_combined()["status"],"schema_observed")
        self.assertFalse((self.path / feed.RETAINED_FILE).exists())


    def test_feed_rate_limit_preserves_safe_reason_and_exact_count(self):
        result = self.run_combined(feed_override=lambda _: httpx.Response(
            429, text=CANARY, headers={"Retry-After": "60"}))
        self.assertEqual((result["status"], result["feed_status"], result["held_reason"],
                          result["http_status"]), ("feed_held", "rate_limited", "http_status", 429))
        self.assertEqual((result["index_requests"], result["raw_records"], result["mcp_requests"]),
                         (1, None, 0))
        self.assertFalse(result["retry_authorized"])

    def test_feed_timeout_preserves_only_static_category(self):
        def fail(request):
            raise httpx.ReadTimeout(CANARY, request=request)
        result = self.run_combined(feed_override=fail)
        self.assertEqual((result["feed_status"], result["held_reason"]),
                         ("response_held", "transport_timeout"))
        self.assertEqual((result["index_requests"], result["raw_records"], result["mcp_requests"]),
                         (1, None, 0))
        self.assertNotIn("http_status", result)

    def test_feed_malformed_json_preserves_only_static_category(self):
        result = self.run_combined(feed_override=lambda _: httpx.Response(
            200, headers={"Content-Type": "application/json"}, content=CANARY.encode()))
        self.assertEqual((result["feed_status"], result["held_reason"]),
                         ("response_held", "invalid_json"))
        self.assertEqual((result["index_requests"], result["raw_records"], result["mcp_requests"]),
                         (1, None, 0))

    def test_feed_noncanonical_still_keeps_confirmed_count(self):
        result = self.run_combined(rows=[{"id": SLUG, "url": PAGE+"?x=1"}])
        self.assertEqual(result["feed_status"], "no_canonical_listing")
        self.assertEqual((result["index_requests"], result["raw_records"], result["mcp_requests"]),
                         (1, 1, 0))
        self.assertNotIn("held_reason", result)

    def test_unknown_fields_and_hostile_reasons_never_public(self):
        for status, reason, code in ((CANARY, CANARY, 700), ([], {}, True)):
            with self.subTest(status_type=type(status)):
                hostile = {"status": status, "held_reason": reason, "http_status": code,
                           "index_requests": 1, "raw_records": None, "raw": CANARY}
                with patch.object(feed, "_run", return_value=hostile):
                    result = probe._combined(feed_factory=lambda:self.fail("feed"),
                              mcp_factory=lambda:self.fail("mcp"), claim_dir=self.path,
                              now=NOW, mode="fixture_only", call_get_job=False)
                self.assertNotIn(CANARY, json.dumps(result))
                self.assertFalse({"feed_status","held_reason","http_status"} & set(result))
                self.assertEqual((result["index_requests"], result["raw_records"],
                                  result["mcp_requests"]), (1, None, 0))
