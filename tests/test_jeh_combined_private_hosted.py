"""Actual bounded fake JEH protocol through ciphertext-only local host carrier."""
import hashlib
import json
import os
import socket
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from job_scout.private_link_report import recipient_public_key
from validation.protected_index_fixture_contract import jeh_combined_private_hosted as private
from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_private_coordinate_schema as codec
from validation.protected_index_fixture_contract import jeh_feed_once as feed

SLUG = "synthetic-fixture-private"
PAGE = f"https://jobseveryhour.com/job/{SLUG}/"
CANDIDATE = "https://jobs.lever.co/synthetic/5f9c09f6-30b6-4b0d-b3ed-76cd01da73bd"
CANARY = "private-test-title-value"
NOW = private.EARLIEST + timedelta(minutes=1)


def rpc(identifier, result):
    return {"jsonrpc":"2.0","id":identifier,"result":result}


class PrivateCombined(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.path=Path(directory.name)
        self.recipient=X25519PrivateKey.from_private_bytes(bytes(range(1,33)))
        self.ephemeral=X25519PrivateKey.from_private_bytes(bytes(range(33,65)))
        self.addCleanup(patch.stopall)
        patch.object(X25519PrivateKey,"generate",return_value=self.ephemeral).start()
        patch.object(socket.socket,"connect",side_effect=AssertionError("network denied")).start()
        patch.object(socket,"getaddrinfo",side_effect=AssertionError("DNS denied")).start()
        self.calls=[]

    def env(self):
        return {**hosted._STERILE_ENV,"OPERATION":"schema_and_get_job","ALLOW_GET_JOB":"true",
            "EXPECTED_SHA":"a"*40,"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
            "GITHUB_REPOSITORY":"NicoCipher/JobSift","GITHUB_REPOSITORY_ID":"1356268330",
            "GITHUB_REF":hosted.BRANCH,"GITHUB_WORKFLOW_REF":hosted.WORKFLOW,"GITHUB_RUN_ATTEMPT":"1",
            "GITHUB_SHA":"a"*40,"GITHUB_WORKFLOW_SHA":"a"*40,"GITHUB_RUN_ID":"123",
            "PRIVATE_RECIPIENT":recipient_public_key(self.recipient),"RUNNER_TEMP":str(self.path)}

    def exercise(self, *, ambiguous=False, failed_cleanup=False):
        def index(req):
            self.calls.append((req.method,str(req.url)))
            return httpx.Response(200,json={"jobs":[{"id":SLUG,"url":PAGE,"title":CANARY}]})
        def mcp(req):
            self.calls.append((req.method,str(req.url)))
            if req.method=="DELETE":
                return httpx.Response(429 if failed_cleanup else 204)
            message=json.loads(req.content)
            method=message["method"]
            if method=="initialize":
                return httpx.Response(200,headers={"Mcp-Session-Id":"synthetic-session"},json=rpc(1,
                    {"protocolVersion":schema.PROTOCOL,"capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}))
            if method=="notifications/initialized":
                return httpx.Response(202)
            if method=="tools/list":
                return httpx.Response(200,json=rpc(2,{"tools":[{"name":"get_job","inputSchema":{"type":"object","properties":{"job":{"type":"string"}},"required":["job"]}}]}))
            self.assertEqual(message["params"],{"name":"get_job","arguments":{"job":PAGE}})
            data={"literalEmployerField":CANDIDATE,"literalEchoField":PAGE,"title":CANARY}
            if ambiguous: data["alternate"]="ftp://alternate.invalid/a"
            return httpx.Response(200,json=rpc(3,{"content":[],"structuredContent":data}))
        report,rc=private._run(self.env(),feed_factory=lambda:httpx.MockTransport(index),mcp_factory=lambda:httpx.MockTransport(mcp),mode="fixture_only",clock=lambda:NOW)
        self.assertEqual((report["index_requests"],report["mcp_requests"],report["employer_requests"]),(1,5,0))
        self.assertEqual(len(self.calls),6)
        public=json.dumps(report)
        for value in (SLUG,PAGE,CANDIDATE,CANARY,"literalEmployerField","literalEchoField","alternate.invalid","synthetic-session"):
            self.assertNotIn(value,public)
        return report,rc

    def test_actual_protocol_then_only_ciphertext_and_exact_pin(self):
        report,rc=self.exercise()
        self.assertEqual(rc,0)
        self.assertTrue(report["encrypted_artifact_ready"])
        target=self.path/codec.ARTIFACT
        self.assertEqual(list(self.path.iterdir()),[target])
        self.assertEqual(target.stat().st_mode & 0o777,0o600)
        envelope=target.read_bytes()
        self.assertLessEqual(len(envelope),codec.MAX_ENVELOPE)
        for value in (SLUG,PAGE,CANDIDATE,CANARY,"literalEmployerField","literalEchoField"):
            self.assertNotIn(value.encode(),envelope)
        pin=codec.IndependentPin(codec.Context(123,1,codec.BRANCH,"a"*40),codec.ARTIFACT,hashlib.sha256(envelope).hexdigest())
        item=codec.open_observation(self.recipient,envelope,independently_authenticated_pin=pin)
        self.assertEqual((item.candidate_field,item.listing_echo_field,item.candidate_url),("literalEmployerField","literalEchoField",CANDIDATE))

    def test_ambiguous_no_artifact(self):
        report,rc=self.exercise(ambiguous=True)
        self.assertEqual(rc,3)
        self.assertFalse(report["encrypted_artifact_ready"])
        self.assertEqual(list(self.path.iterdir()),[])

    def test_failed_cleanup_no_artifact(self):
        report,rc=self.exercise(failed_cleanup=True)
        self.assertEqual(rc,3)
        self.assertFalse(report["encrypted_artifact_ready"])
        self.assertEqual(list(self.path.iterdir()),[])

    def test_preflight_all_holds_before_transport(self):
        deny=lambda:self.fail("transport opened before authority")
        for changes,now in (({},private.EARLIEST-timedelta(seconds=1)),({},private.LATEST),
                ({"PRIVATE_RECIPIENT":"invalid"},NOW),({"GITHUB_RUN_ATTEMPT":"2"},NOW),
                ({"EXPECTED_SHA":"b"*40},NOW),({"OPERATION":"schema_only","ALLOW_GET_JOB":"false"},NOW),
                ({"PRODUCTION_SECRET":"synthetic"},NOW)):
            with self.subTest(changes=changes,now=now),self.assertRaises(ValueError):
                private._run({**self.env(),**changes},feed_factory=deny,mcp_factory=deny,mode="fixture_only",clock=lambda:now)
        (self.path/codec.ARTIFACT).write_bytes(b"not-overwritten")
        with self.assertRaises(ValueError):
            private._run(self.env(),feed_factory=deny,mcp_factory=deny,mode="fixture_only",clock=lambda:NOW)
        self.assertEqual((self.path/codec.ARTIFACT).read_bytes(),b"not-overwritten")

    def test_workflow_static_shell_and_encrypted_only_output(self):
        workflow=Path(".github/workflows/review-source-search.yml").read_text()
        self.assertNotIn("schedule:",workflow)
        self.assertNotIn("secrets.",workflow)
        self.assertNotIn("schema_only",workflow)
        self.assertIn("private_recipient:",workflow)
        self.assertIn("persist-credentials: false",workflow)
        self.assertEqual(workflow.count("actions/upload-artifact@v4"),1)
        self.assertIn("path: ${{ runner.temp }}/jeh-private-coordinate-schema.enc",workflow)
        self.assertIn("retention-days: 1",workflow)
        self.assertIn("2>/dev/null",workflow)
        from textwrap import dedent
        for block in workflow.split("        run: |\n")[1:]:
            script=dedent(block.split("\n      -",1)[0])
            self.assertEqual(subprocess.run(["bash","-n","-c",script],check=False).returncode,0)


if __name__=="__main__": unittest.main()
