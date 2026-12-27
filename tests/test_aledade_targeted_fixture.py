import socket
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx

from job_scout.aledade_targeted_fixture import run_fixture
from job_scout.private_delivery_evidence import open_private_delivery_evidence, open_private_targeted_board_evidence
from job_scout.private_link_report import generate_recipient_key, recipient_public_key


class TargetedFixture(unittest.TestCase):
    def case(self, mode="valid"):
        now = datetime.now(UTC)
        key = generate_recipient_key()
        calls = []
        def posting(i, detail=False):
            ident = f"22222222-2222-2222-2222-{i:012d}"
            url = f"https://jobs.lever.co/aledade/{ident}"
            return {"id": ident, "text": "Sales Manager" if detail and mode == "wrong_role" else "Senior Software Engineer",
                    "hostedUrl": url, "applyUrl": url + "/apply", "workplaceType": "hybrid" if detail and mode == "hybrid" else "remote",
                    "country": "GB" if detail and mode == "wrong_region" else "US",
                    "categories": {"location": "Remote, UK" if detail and mode == "wrong_region" else "Remote, US"},
                    "createdAt": int((now-timedelta(hours=80 if detail and mode == "stale" else 1)).timestamp()*1000),
                    "descriptionPlain": "Remote US software engineering"}
        def handler(request):
            calls.append(str(request.url))
            self.assertEqual(request.method, "GET")
            self.assertNotIn("cookie", request.headers)
            if request.url.path == "/v0/postings/aledade":
                self.assertEqual(dict(request.url.params), {"mode": "json", "skip": "0", "limit": "50"})
                rows = [posting(i) for i in range(1, 4)]
                if mode == "duplicate":
                    rows = [rows[0], rows[0]]
                if mode == "cookie":
                    return httpx.Response(200, json=rows, headers={"Set-Cookie":"fixture=1"})
                if mode == "overrun":
                    rows = [posting(i) for i in range(1, 52)]
                if mode == "foreign":
                    rows[0]["applyUrl"] = "https://example.invalid/anything"
                    rows = rows[:1]
                return httpx.Response(200, json=rows)
            if request.url.host == "api.lever.co":
                i = int(request.url.path[-12:])
                if mode == "wrong_identity":
                    return httpx.Response(200, json=posting(i+1, True))
                if mode == "throttle":
                    return httpx.Response(429)
                if mode == "closed":
                    return httpx.Response(410)
                return httpx.Response(200, json=posting(i, True))
            self.assertEqual(request.url.host, "jobs.lever.co")
            if mode == "form_closed":
                return httpx.Response(410)
            if mode == "redirect":
                return httpx.Response(302, headers={"Location": "https://example.invalid"})
            return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>', headers={"Content-Type": "text/html"})
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            result = run_fixture(httpx.MockTransport(handler), recipient=recipient_public_key(key), run_id=1, attempt=1, head_sha="a"*40)
        self.assertEqual(len(calls), result.list_gets+result.detail_gets+result.form_gets)
        self.assertLessEqual(len(calls), 5)
        self.assertLessEqual(result.detail_gets, 2)
        self.assertLessEqual(result.form_gets, 2)
        if result.ciphertext:
            evidence = open_private_targeted_board_evidence(key, result.ciphertext, run_id=1, attempt=1, head_sha="a"*40)
            self.assertEqual(evidence.source, "targeted_lever_board")
            self.assertEqual(evidence.source_record_id, "lever:global:aledade:"+evidence.job.source_job_id)
            self.assertNotIn(b"jobs.lever.co", result.ciphertext)
            with self.assertRaises(ValueError):
                open_private_delivery_evidence(key, result.ciphertext, run_id=1, attempt=1, head_sha="a"*40)
            with self.assertRaises(ValueError):
                open_private_targeted_board_evidence(key, result.ciphertext, run_id=2, attempt=1, head_sha="a"*40)
            with self.assertRaises(ValueError):
                open_private_targeted_board_evidence(generate_recipient_key(), result.ciphertext, run_id=1, attempt=1, head_sha="a"*40)
        return result
    def test_positive(self):
        result = self.case()
        self.assertIsNotNone(result.ciphertext)
        self.assertEqual((result.list_gets, result.raw_rows, result.detail_gets, result.form_gets), (1,3,1,1))
    def test_negative(self):
        for mode, details, forms in (("duplicate",0,0), ("overrun",0,0), ("foreign",0,0), ("cookie",0,0), ("wrong_identity",1,0), ("stale",2,0),
                                      ("wrong_role",2,0), ("wrong_region",2,0), ("hybrid",2,0), ("closed",2,0),
                                      ("throttle",1,0), ("form_closed",2,2), ("redirect",1,1)):
            with self.subTest(mode=mode):
                result = self.case(mode)
                self.assertIsNone(result.ciphertext)
                self.assertEqual((result.detail_gets,result.form_gets),(details, forms))

    def test_real_transport_denied(self):
        key = generate_recipient_key()
        with httpx.HTTPTransport() as transport:
            with self.assertRaisesRegex(ValueError, "fixture only"):
                run_fixture(transport, recipient=recipient_public_key(key), run_id=1, attempt=1, head_sha="a"*40)
