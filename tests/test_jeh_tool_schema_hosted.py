"""Schema-only fake protocol; no feed/search/get/employer, no real key."""
import hashlib
import json
import socket
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from job_scout.private_link_report import recipient_public_key
from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_private_tool_schema as codec
from validation.protected_index_fixture_contract import jeh_tool_schema_hosted as runner
from validation.protected_index_fixture_contract.jeh_combined_private_hosted import EARLIEST

CANARY="fixture private description never retained"
NOW=EARLIEST+timedelta(hours=1)


def declarations():
    return {"tools":[{"name":"search_jobs","description":CANARY,"annotations":{"readOnlyHint":True,"title":CANARY},
                      "inputSchema":{"type":"object","properties":{
                          "query":{"type":"string","description":CANARY,"minLength":1,"default":"private-default-canary"},
                          "limit":{"type":"integer","minimum":5,"maximum":30,"default":10},
                          "location":{"anyOf":[{"type":"string","enum":["private-enum-one","private-enum-two"]},{"type":"null"}],"default":None}},
                          "required":["query"],"additionalProperties":False},
                      "outputSchema":{"type":"object","properties":{"jobs":{"type":"array","items":{"type":"object","properties":{"id":{"type":"string"}},"required":["id"]}}}}},
                     {"name":"get_job","inputSchema":{"type":"object","properties":{"job":{"type":"string"}},"required":["job"],"additionalProperties":False},
                      "outputSchema":{"type":"object","properties":{"apply_url":{"type":"string","format":"uri"},"extra":{"$ref":"#/$defs/Extra"}},"$defs":{"Extra":{"type":"boolean"}}}}]}


def rpc(identifier,result):return {"jsonrpc":"2.0","id":identifier,"result":result}

class SchemaOnly(unittest.TestCase):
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
        return {**hosted._STERILE_ENV,"OPERATION":codec.OPERATION,"ALLOW_GET_JOB":"false",
            "EXPECTED_SHA":"c"*40,"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
            "GITHUB_REPOSITORY":"NicoCipher/JobSift","GITHUB_REPOSITORY_ID":"1356268330",
            "GITHUB_REF":hosted.BRANCH,"GITHUB_WORKFLOW_REF":hosted.WORKFLOW,"GITHUB_RUN_ATTEMPT":"1",
            "GITHUB_SHA":"c"*40,"GITHUB_WORKFLOW_SHA":"c"*40,"GITHUB_RUN_ID":"321",
            "PRIVATE_RECIPIENT":recipient_public_key(self.recipient),"RUNNER_TEMP":str(self.path)}

    def execute(self, *, session=False, scenario="normal"):
        def mcp(req):
            self.assertEqual(str(req.url),schema.ENDPOINT)
            if req.method=="DELETE":
                self.calls.append("cleanup")
                return httpx.Response(429 if scenario=="cleanup" else 204)
            obj=json.loads(req.content);method=obj["method"];self.calls.append(method)
            if method=="initialize":
                return httpx.Response(200,headers={"Mcp-Session-Id":"fixture-session"} if session else {},
                    json=rpc(1,{"protocolVersion":schema.PROTOCOL,"capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}))
            if method=="notifications/initialized":return httpx.Response(202)
            self.assertEqual(method,"tools/list")
            if scenario=="rate":return httpx.Response(429)
            if scenario=="oversize":return httpx.Response(200,content=b"x"*(schema.BODY_CAP+1),headers={"Content-Type":"application/json"})
            result=declarations()
            if scenario=="unsupported":result["tools"][0]["inputSchema"]["oneOf"]=[]
            if scenario=="external_ref":result["tools"][0]["inputSchema"]["$ref"]="https://foreign.invalid/schema"
            if scenario=="bad_name":result["tools"][0]["inputSchema"]["properties"]["https://private.invalid"]={"type":"string"}
            if scenario=="null_output":result["tools"][0]["outputSchema"]=None
            return httpx.Response(200,json=rpc(2,result))
        report,rc=runner._run(self.env(),mcp_factory=lambda:httpx.MockTransport(mcp),clock=lambda:NOW)
        self.assertEqual(report["mcp_requests"],len(self.calls))
        self.assertLessEqual(len(self.calls),4 if session else 3)
        self.assertEqual((report["index_requests"],report["search_requests"],report["get_job_requests"],report["employer_requests"]),(0,0,0,0))
        self.assertLessEqual(report["accepted_mcp_body_bytes"],(4 if session else 3)*schema.BODY_CAP)
        for value in (CANARY,"private-default-canary","private-enum-one","apply_url","location","fixture-session"):
            self.assertNotIn(value,json.dumps(report))
        return report,rc

    def recover(self):
        data=(self.path/codec.ARTIFACT).read_bytes()
        self.assertEqual((self.path/codec.ARTIFACT).stat().st_mode&0o777,0o600)
        for value in (CANARY,"private-default-canary","private-enum-one","apply_url","location"):
            self.assertNotIn(value.encode(),data)
        context=codec.Context(321,1,codec.BRANCH,"c"*40)
        pin=codec.IndependentPin(context,codec.ARTIFACT,hashlib.sha256(data).hexdigest())
        result=codec.open_tools(self.recipient,data,independently_authenticated_pin=pin)
        self.assertEqual(result,codec.project_tools(declarations()))
        for value in (CANARY,"private-default-canary","private-enum-one"):
            self.assertNotIn(value,json.dumps(result))
        self.assertEqual(result["tools"]["search_jobs"]["inputSchema"]["properties"]["limit"]["minimum"],5)
        self.assertEqual(result["tools"]["get_job"]["outputSchema"]["properties"]["apply_url"]["format"],"uri")
        for wrong in (replace(pin,artifact="wrong"),replace(pin,envelope_sha256="0"*64),replace(pin,context=replace(context,run_id=322))):
            with self.assertRaises(ValueError):codec.open_tools(self.recipient,data,independently_authenticated_pin=wrong)
        altered=json.loads(data);altered["ciphertext"]=("A" if altered["ciphertext"][0]!="A" else "B")+altered["ciphertext"][1:]
        changed=codec._json(altered)
        with self.assertRaises(ValueError):codec.open_tools(self.recipient,changed,independently_authenticated_pin=replace(pin,envelope_sha256=hashlib.sha256(changed).hexdigest()))

    def test_sessionless_exact_three_and_private_schema(self):
        report,rc=self.execute()
        self.assertEqual((rc,report["status"],self.calls),(0,"tool_schema_observed",["initialize","notifications/initialized","tools/list"]))
        self.recover()

    def test_session_cleanup_exact_four(self):
        report,rc=self.execute(session=True)
        self.assertEqual((rc,report["mcp_requests"],self.calls[-1]),(0,4,"cleanup"))
        self.recover()

    def test_unsupported_oversized_and_cleanup_held_no_artifact(self):
        for scenario,expected in (("unsupported",4),("external_ref",4),("bad_name",4),("null_output",4),("rate",3),("oversize",3),("cleanup",4)):
            with self.subTest(scenario=scenario):
                self.calls.clear()
                report,rc=self.execute(session=True,scenario=scenario)
                self.assertEqual((rc,report["mcp_requests"],report["encrypted_artifact_ready"]),(3,expected,False))
                self.assertEqual(list(self.path.iterdir()),[])

    def test_preflight_no_source_on_wrong_operation_or_key(self):
        deny=lambda:self.fail("MCP opened")
        for change in ({"ALLOW_GET_JOB":"true"},{"OPERATION":"standalone_search_get_job"},{"PRIVATE_RECIPIENT":"bad"},{"EXPECTED_SHA":"b"*40}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                runner._run({**self.env(),**change},mcp_factory=deny,clock=lambda:NOW)

    def test_workflow_exact_schema_only_no_tool_invocation(self):
        text=Path(".github/workflows/review-source-search.yml").read_text()
        self.assertIn("standalone_tool_schema_only:false",text)
        self.assertNotIn("standalone_search_get_job",text)
        self.assertNotIn("schema_and_get_job",text)
        self.assertNotIn("secrets.",text)
        self.assertIn("jeh_tool_schema_hosted",text)
        self.assertIn("jeh-private-tool-schema.enc",text)
        self.assertIn("retention-days: 1",text)
        for block in text.split("        run: |\n")[1:]:
            self.assertEqual(subprocess.run(["bash","-n","-c",dedent(block.split("\n      -",1)[0])],check=False).returncode,0)


if __name__=="__main__": unittest.main()
