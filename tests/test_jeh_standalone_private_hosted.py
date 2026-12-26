"""No-feed, role-first standalone protocol tests; all transport is synthetic."""
import hashlib
import json
import socket
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from job_scout.private_link_report import recipient_public_key
from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_standalone_private_hosted as runner
from validation.protected_index_fixture_contract import jeh_private_coordinate_schema as codec
from validation.protected_index_fixture_contract import jeh_private_tool_schema as evidence
from validation.protected_index_fixture_contract.jeh_combined_private_hosted import EARLIEST

SLUG="synthetic-search-private"
PAGE=f"https://jobseveryhour.com/job/{SLUG}/"
CANDIDATE="https://jobs.smartrecruiters.com/fixture/7654321-software"
NOW=EARLIEST+timedelta(hours=1)


def rpc(identifier,result):
    return {"jsonrpc":"2.0","id":identifier,"result":result}


class Standalone(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)
        self.recipient=X25519PrivateKey.from_private_bytes(bytes(range(1,33)))
        self.ephemeral=X25519PrivateKey.from_private_bytes(bytes(range(33,65)))
        self.addCleanup(patch.stopall)
        patch.object(X25519PrivateKey,"generate",return_value=self.ephemeral).start()
        patch.object(socket.socket,"connect",side_effect=AssertionError("network denied")).start()
        patch.object(socket,"getaddrinfo",side_effect=AssertionError("DNS denied")).start()
        self.calls=[]

    def env(self):
        return {**hosted._STERILE_ENV,"OPERATION":runner.OPERATION,"ALLOW_GET_JOB":"true",
            "EXPECTED_SHA":"b"*40,"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
            "GITHUB_REPOSITORY":"NicoCipher/JobSift","GITHUB_REPOSITORY_ID":"1356268330",
            "GITHUB_REF":hosted.BRANCH,"GITHUB_WORKFLOW_REF":hosted.WORKFLOW,"GITHUB_RUN_ATTEMPT":"1",
            "GITHUB_SHA":"b"*40,"GITHUB_WORKFLOW_SHA":"b"*40,"GITHUB_RUN_ID":"321",
            "PRIVATE_RECIPIENT":recipient_public_key(self.recipient),"RUNNER_TEMP":str(self.path)}

    def execute(self, *, session=False, scenario="normal", remote=True):
        def mcp(req):
            self.assertEqual(str(req.url),schema.ENDPOINT)
            self.assertNotIn("authorization",req.headers)
            self.assertNotIn("cookie",req.headers)
            if req.method=="DELETE":
                self.calls.append("cleanup")
                self.assertTrue(session)
                return httpx.Response(429 if scenario=="cleanup" else 204)
            obj=json.loads(req.content)
            method=obj["method"]
            if method=="initialize":
                self.calls.append("initialize")
                return httpx.Response(200,headers={"Mcp-Session-Id":"fixture-session"} if session else {},
                    json=rpc(1,{"protocolVersion":schema.PROTOCOL,"capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}))
            if method=="notifications/initialized":
                self.calls.append("notify")
                return httpx.Response(202)
            if method=="tools/list":
                self.calls.append("list")
                props={"query":{"type":"string"},"limit":{"type":"integer","minimum":1,"maximum":10},
                       "fixture_switch":{"type":"boolean","default":False},"fixture_page":{"type":"integer","default":1},
                       "fixture_enum":{"type":"string","enum":["fictional"]}}
                if remote: props["remote_only"]={"type":"boolean","default":False}
                if scenario=="wrong_schema": props["limit"]={"type":"string"}
                if scenario=="bad_cap": props["limit"]={"type":"integer","minimum":10}
                tool={"name":"search_jobs","inputSchema":{"type":"object","properties":props},"annotations":{"readOnlyHint":True,"destructiveHint":False}}
                if scenario=="annotation_missing": tool["annotations"]={"readOnlyHint":True}
                if scenario=="required_extra": tool["inputSchema"]["required"]=["fixture_switch"]
                if scenario=="declared_conflict": tool["outputSchema"]={"type":"object","properties":{"other":{"type":"array","items":{"type":"object"}}}}
                if scenario=="declared_item_conflict":
                    tool["outputSchema"]={"type":"object","properties":{"observedList":{"type":"array","items":{"type":"object","properties":{"id":{"type":"integer"}},"required":["id"],"additionalProperties":False}}}}
                if scenario=="declared_null": tool["outputSchema"]=None
                if scenario=="valid_declared":
                    tool["outputSchema"]={"type":"object","properties":{"observedList":{"type":"array","items":{"type":"object","properties":{"actualId":{"type":"string"},"actualPage":{"type":"string"},"title":{"type":"string"}},"required":["actualId","actualPage"],"additionalProperties":False}}},"required":["observedList"],"additionalProperties":False}
                getter={"name":"get_job","inputSchema":{"type":"object","properties":{"job":{"type":"string"}},"required":["job"]},"annotations":{"readOnlyHint":True,"destructiveHint":False}}
                if scenario=="get_declared_conflict": getter["outputSchema"]={"type":"object","properties":{"id":{"type":"integer"}},"required":["id"],"additionalProperties":False}
                if scenario=="get_declared_null": getter["outputSchema"]=None
                if scenario=="get_declared_unsupported": getter["outputSchema"]={"type":"object","oneOf":[]}
                if scenario=="valid_declared": getter["outputSchema"]={"type":"object","properties":{
                    "literalEcho":{"type":"string"},"actualEmployerField":{"type":"string"},"title":{"type":"string"}},
                    "required":["literalEcho","actualEmployerField"],"additionalProperties":False}
                declared={"tools":[tool,getter]}
                # Synthetic declarations deliberately never match the actual
                # private observation pin. A test-only pin binds a specific
                # fixture projection rather than copying real provider schema.
                if scenario!="projection_drift":
                    try:
                        schema.OBSERVED_TOOL_SCHEMA_SHA256=hashlib.sha256(evidence._json(evidence.project_tools(declared))).hexdigest()
                    except ValueError:
                        pass
                return httpx.Response(200,json=rpc(2,declared))
            name=obj["params"]["name"]
            self.calls.append(name)
            if name=="search_jobs":
                self.assertEqual(obj["params"]["arguments"],{"query":schema.SEARCH_QUERY,"limit":3,"remote_only":True})
                if scenario=="rate": return httpx.Response(429)
                if scenario=="unstructured": return httpx.Response(200,json=rpc(3,{"content":[{"type":"text","text":PAGE}]}))
                count=4 if scenario=="overrun" else 1
                rows=[{"actualId":SLUG,"actualPage":PAGE,"title":"nonprivate fixture role"} for _ in range(count)]
                if scenario=="wrong_identity": rows[0]["actualId"]="wrong"
                if scenario=="alternate": rows[0]["alt"]="https%3A%2F%2Fother.invalid"
                if scenario=="duplicate": rows*=2
                return httpx.Response(200,json=rpc(3,{"content":[],"structuredContent":{"observedList":rows}}))
            self.assertEqual(name,"get_job")
            self.assertEqual(obj["id"],4)
            self.assertEqual(obj["params"]["arguments"],{"job":PAGE})
            echo=PAGE if scenario!="wrong_echo" else "https://jobseveryhour.com/job/wrong/"
            return httpx.Response(200,json=rpc(4,{"content":[],"structuredContent":{"literalEcho":echo,"actualEmployerField":CANDIDATE,"title":"canary-private-title"}}))
        with patch.object(schema,"OBSERVED_TOOL_SCHEMA_SHA256",schema.OBSERVED_TOOL_SCHEMA_SHA256):
            report,rc=runner._run(self.env(),mcp_factory=lambda:httpx.MockTransport(mcp),clock=lambda:NOW)
        self.assertEqual(report["mcp_requests"],len(self.calls))
        self.assertEqual(report["index_requests"],0)
        self.assertEqual(report["employer_requests"],0)
        self.assertLessEqual(report["accepted_mcp_body_bytes"],6*schema.BODY_CAP)
        self.assertLessEqual(report["mcp_requests"],6 if session else 5)
        for value in (SLUG,PAGE,CANDIDATE,"literalEcho","actualEmployerField","canary-private-title"):
            self.assertNotIn(value,json.dumps(report))
        return report,rc

    def test_sessionless_search_and_exact_private_get(self):
        report,rc=self.execute()
        self.assertEqual((rc,report["search_requests"],report["get_job_requests"],report["search_raw_records"]),(0,1,1,1))
        self.assertEqual(self.calls,["initialize","notify","list","search_jobs","get_job"])
        data=(self.path/codec.ARTIFACT).read_bytes()
        context=codec.Context(321,1,codec.BRANCH,"b"*40,runner.OPERATION)
        pin=codec.IndependentPin(context,codec.ARTIFACT,hashlib.sha256(data).hexdigest())
        item=codec.open_observation(self.recipient,data,independently_authenticated_pin=pin)
        self.assertEqual((item.candidate_url,item.candidate_field,item.listing_echo_field),(CANDIDATE,"actualEmployerField","literalEcho"))
        with self.assertRaises(ValueError):
            codec.open_observation(self.recipient,data,independently_authenticated_pin=codec.IndependentPin(codec.Context(321,1,codec.BRANCH,"b"*40),codec.ARTIFACT,pin.envelope_sha256))

    def test_sessionful_six_including_cleanup(self):
        report,rc=self.execute(session=True,scenario="valid_declared")
        self.assertEqual(rc,0)
        self.assertEqual(self.calls[-2:],["get_job","cleanup"])
        self.assertEqual(report["mcp_requests"],6)

    def test_schema_incompatible_no_search(self):
        for scenario in ("wrong_schema","bad_cap","projection_drift","annotation_missing","required_extra","declared_null","get_declared_null","get_declared_unsupported"):
            with self.subTest(scenario=scenario):
                self.calls.clear()
                report,rc=self.execute(scenario=scenario)
                self.assertEqual(rc,3)
                self.assertEqual(report["status"],"search_schema_held")
                self.assertEqual(report["search_requests"],0)
                self.assertEqual(report["get_job_requests"],0)
                self.assertEqual(self.calls,["initialize","notify","list"])

    def test_required_remote_filter_must_be_advertised(self):
        report,rc=self.execute(remote=False)
        self.assertEqual((rc,report["status"],report["search_requests"],report["get_job_requests"]),(3,"search_schema_held",0,0))
        self.assertEqual(self.calls,["initialize","notify","list"])

    def test_search_hold_no_get_job(self):
        for scenario,status,count in (("wrong_identity","search_identity_held",1), ("alternate","search_identity_held",1),
                ("duplicate","search_identity_held",2),("overrun","search_record_overrun",4),
                ("unstructured","search_shape_held",None),("declared_conflict","search_shape_held",1),("declared_item_conflict","search_shape_held",1)):
            with self.subTest(scenario=scenario):
                self.calls.clear()
                report,rc=self.execute(session=True,scenario=scenario)
                self.assertEqual(rc,3)
                self.assertEqual((report["search_status"],report["search_raw_records"],report["get_job_requests"]),(status,count,0))
                self.assertEqual(self.calls,["initialize","notify","list","search_jobs","cleanup"])
                self.assertEqual(list(self.path.iterdir()),[])

    def test_rate_and_cleanup_holds_no_retry_no_ciphertext(self):
        for scenario,expected in (("rate",4),("cleanup",6),("wrong_echo",6)):
            with self.subTest(scenario=scenario):
                self.calls.clear()
                report,rc=self.execute(session=True,scenario=scenario)
                self.assertEqual(rc,3)
                self.assertEqual(len(self.calls),expected)
                self.assertFalse(report["encrypted_artifact_ready"])
                self.assertEqual(list(self.path.iterdir()),[])

    def test_get_declared_output_contradiction_no_ciphertext(self):
        for scenario in ("get_declared_conflict",):
            with self.subTest(scenario=scenario):
                self.calls.clear()
                report,rc=self.execute(session=True,scenario=scenario)
                self.assertEqual((rc,report["status"],report["get_job_requests"],report["mcp_requests"]),(3,"get_job_shape_held",1,6))
                self.assertFalse(report["encrypted_artifact_ready"])
                self.assertNotIn("coordinate_status",report)
                self.assertEqual(list(self.path.iterdir()),[])

    def test_explicit_mode_bad_key_and_time_before_transport(self):
        deny=lambda:self.fail("unauthorized MCP transport")
        for changes,now in (({"OPERATION":"schema_and_get_job"},NOW),({"PRIVATE_RECIPIENT":"bad"},NOW),({},EARLIEST-timedelta(seconds=1))):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                runner._run({**self.env(),**changes},mcp_factory=deny,clock=lambda:now)

    def test_declared_output_item_and_scalar_types_are_authoritative(self):
        row={"actualId":SLUG,"actualPage":PAGE}
        result={"observedList":[row],"total":1}
        valid_item={"type":"object","properties":{"actualId":{"type":"string"},"actualPage":{"type":"string"}},
                    "required":["actualId","actualPage"],"additionalProperties":False}
        def declaration(item, total={"type":"integer"}):
            return {"type":"object","properties":{"observedList":{"type":"array","items":item},"total":total},
                    "required":["observedList","total"],"additionalProperties":False}
        for bad in (
            declaration({"type":"object","properties":{"id":{"type":"integer"}},"required":["id"],"additionalProperties":False}),
            declaration({**valid_item,"properties":{**valid_item["properties"],"actualId":{"type":"integer"}}}),
            declaration({**valid_item,"required":["actualId","actualPage","missing"]}),
            declaration({**valid_item,"properties":{"actualId":{"type":"string"}},"required":["actualId"]}),
            declaration(valid_item,{"type":"string"}),
            declaration({**valid_item,"properties":{**valid_item["properties"],"actualPage":{"type":"string","format":"uri"}}}),
            {**declaration(valid_item),"required":["observedList","missing"]},
            {**declaration(valid_item),"properties":{"observedList":{"type":"array","items":valid_item}}},
            None,
        ):
            with self.subTest(bad=bad):
                self.assertEqual(schema.search_listing(result,bad),("search_shape_held",1,None))
        self.assertEqual(schema.search_listing(result,declaration(valid_item))[0],"search_listing_retained")
        self.assertEqual(schema.search_listing(result)[0],"search_listing_retained")

    def test_workflow_exact_new_mode_only(self):
        text=Path(".github/workflows/review-source-search.yml").read_text()
        self.assertIn("standalone_search_get_job:true",text)
        self.assertIn("jeh_standalone_private_hosted",text)
        self.assertNotIn("schema_and_get_job",text)
        self.assertNotIn("secrets.",text)
        self.assertIn("retention-days: 1",text)


if __name__=="__main__": unittest.main()
