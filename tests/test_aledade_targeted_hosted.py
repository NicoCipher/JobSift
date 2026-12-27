import contextlib
import io
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from job_scout.aledade_targeted_fixture import Result
from job_scout.aledade_targeted_hosted import _REQUIRED, run_hosted
from job_scout.private_link_report import generate_recipient_key, recipient_public_key


class HostedTests(unittest.TestCase):
    def test_exact_scope_before_constructor(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {**_REQUIRED, "GITHUB_RUN_ID": "1", "APPROVED_RUN_ID": "1",
                   "GITHUB_SHA": "a"*40, "GITHUB_WORKFLOW_SHA": "a"*40, "EXPECTED_SHA": "a"*40,
                   "PRIVATE_RECIPIENT": recipient_public_key(generate_recipient_key()),
                   "RUNNER_TEMP": temp, "GITHUB_OUTPUT": str(Path(temp)/"out")}
            with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")), patch("job_scout.aledade_targeted_hosted.httpx.HTTPTransport") as constructor:
                for key in env:
                    with self.subTest(key=key), self.assertRaises((ValueError, KeyError)):
                        run_hosted({k:v for k,v in env.items() if k != key})
                for extra in ("HEADCOUNTLABS_API_KEY","NEON_DATABASE_URL","GOOGLE_SERVICE_ACCOUNT_JSON","HTTPS_PROXY","UNKNOWN"):
                    with self.assertRaises(ValueError):
                        run_hosted({**env,extra:""})
                for key in ("GITHUB_ACTOR_ID","APPROVED_RUN_ID","EXPECTED_SHA","GITHUB_RUN_ATTEMPT","GITHUB_WORKFLOW_SHA"):
                    with self.assertRaises(ValueError):
                        run_hosted({**env,key:"wrong"})
                constructor.assert_not_called()
                with patch("job_scout.aledade_targeted_hosted._run_bounded", return_value=Result(1, 0, 0, 0, False, {}, None)) as proof, contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(run_hosted(env), 0)
                    self.assertIn("private_rows: 0",out.getvalue())
                    proof.assert_called_once()
                self.assertEqual(constructor.call_count,1)
                kwargs=constructor.call_args.kwargs
                self.assertIs(kwargs["verify"],True)
                self.assertIs(kwargs["trust_env"],False)
                self.assertEqual(kwargs["retries"],0)
                self.assertEqual(kwargs["limits"].max_keepalive_connections,0)
                self.assertFalse((Path(temp)/"targeted-board.enc").exists())

    def test_actual_guarded_encrypted_fixture(self):
        from datetime import UTC, datetime, timedelta

        import httpx

        from job_scout.private_delivery_evidence import open_private_targeted_board_evidence, validate_private_delivery_envelope

        key = generate_recipient_key()
        posting = "22222222-2222-2222-2222-000000000001"
        hosted = f"https://jobs.lever.co/aledade/{posting}"
        row = {"id": posting, "text": "Senior Software Engineer", "hostedUrl": hosted,
               "applyUrl": hosted+"/apply", "workplaceType": "remote", "country": "US",
               "categories": {"location":"Remote, US"}, "createdAt": int((datetime.now(UTC)-timedelta(hours=1)).timestamp()*1000),
               "descriptionPlain": "Remote US software engineering"}
        calls = []
        def handler(req):
            calls.append(str(req.url))
            if req.url.path == "/v0/postings/aledade":
                return httpx.Response(200,json=[row])
            if req.url.host == "api.lever.co":
                return httpx.Response(200,json=row)
            return httpx.Response(200,text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',headers={"Content-Type":"text/html"})
        with tempfile.TemporaryDirectory() as temp:
            env = {**_REQUIRED, "GITHUB_RUN_ID": "1", "APPROVED_RUN_ID": "1",
                   "GITHUB_SHA": "a"*40, "GITHUB_WORKFLOW_SHA": "a"*40, "EXPECTED_SHA": "a"*40,
                   "PRIVATE_RECIPIENT": recipient_public_key(key),
                   "RUNNER_TEMP": temp, "GITHUB_OUTPUT": str(Path(temp)/"out")}
            with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")), patch("job_scout.aledade_targeted_hosted.httpx.HTTPTransport",return_value=httpx.MockTransport(handler)) as constructor, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(run_hosted(env),0)
                self.assertEqual(constructor.call_count,1)
                ciphertext=(Path(temp)/"targeted-board.enc").read_bytes()
                self.assertEqual((Path(temp)/"out").read_text(),"sealed=true\n")
                self.assertEqual(out.getvalue(),"list_gets: 1\nraw_rows: 1\ndetail_gets: 1\nform_gets: 1\nprivate_rows: 1\nstatus: complete\n")
                evidence=open_private_targeted_board_evidence(key,ciphertext,run_id=1,attempt=1,head_sha="a"*40)
                self.assertEqual(evidence.job.source_job_id,posting)
                with self.assertRaises(ValueError):
                    validate_private_delivery_envelope(ciphertext,recipient_public_key(key),run_id=1,attempt=1,head_sha="a"*40)
                with self.assertRaises(ValueError):
                    run_hosted(env) # Existing immutable report blocks rerun before constructor.
                self.assertEqual(constructor.call_count,1)
                self.assertEqual(len(calls),3)
