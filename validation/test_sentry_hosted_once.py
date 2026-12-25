"""No-network fake controls for the prospective branch-only smoke proof."""

import copy
import hashlib
import os
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import certifi
import urllib3
from sentry_sdk.envelope import Envelope

from validation import sentry_hosted_once as smoke

HEAD = "a" * 40
HOST = "o123.ingest.de.sentry.io"
PROJECT = "456"
DSN = "https://" + "a" * 32 + "@" + HOST + "/" + PROJECT
ENV = {
    "GITHUB_REPOSITORY": smoke.REPOSITORY,
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REF": smoke.REF,
    "GITHUB_WORKFLOW_REF": smoke.WORKFLOW_REF,
    "GITHUB_WORKFLOW_SHA": HEAD,
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_RUN_ID": "12345",
    "GITHUB_SHA": HEAD,
    "JS_APPROVED_RUN_ID": "12345",
    "JS_APPROVED_SHA": HEAD,
    "JS_APPROVED_PROJECT_ID": PROJECT,
    "JS_APPROVED_DSN_SHA256": hashlib.sha256(DSN.encode()).hexdigest(),
    "JS_TEST_DSN": DSN,
}
EVENT = {
    "event_id": "0" * 32,
    "level": "error",
    "platform": "python",
    "exception": {
        "values": [
            {
                "type": "JobSiftBackendError",
                "value": "unexpected_source_discovery_error",
                "mechanism": {"type": "generic", "handled": False},
                "stacktrace": {
                    "frames": [
                        {"filename": "job_scout/source_discovery.py", "lineno": 100, "in_app": True}
                    ]
                },
            }
        ]
    },
}


def body(event=EVENT, **headers):
    envelope = Envelope(headers={"event_id": event["event_id"], **headers})
    envelope.add_event(event)
    return envelope.serialize()


def pool(**changes):
    options = {
        "cert_reqs": "CERT_REQUIRED",
        "ca_certs": certifi.where(),
        "timeout": urllib3.Timeout(total=1.0),
        "retries": False,
    }
    options.update(changes)
    return urllib3.PoolManager(**options)


def kwargs(guard, **changes):
    result = {
        "body": body(),
        "headers": {"Content-Type": "application/x-sentry-envelope", "X-Sentry-Auth": guard.auth},
        "retries": False,
        "redirect": False,
        "preload_content": False,
    }
    result.update(changes)
    return result


class TestAuthority(unittest.TestCase):
    def test_exact_authority_before_secret(self):
        env = dict(ENV)
        del env["JS_TEST_DSN"]
        smoke.authority(env, HEAD)
        self.assertEqual(smoke.approved_dsn(ENV, HEAD), (DSN, HOST, PROJECT))

    def test_every_context_pin_and_external_pin_refused(self):
        for key in smoke.CONTEXT_KEYS:
            with self.subTest(key=key):
                env = dict(ENV)
                env[key] = "wrong"
                with self.assertRaises(smoke.Refused):
                    smoke.approved_dsn(env, HEAD)
        with self.assertRaises(smoke.Refused):
            smoke.approved_dsn(ENV, "b" * 40)

    def test_reapproved_wrong_project_or_unsafe_dns_still_refused(self):
        for dsn in (
            DSN.replace("/456", "/457"),
            DSN.replace(".de.", "."),
            DSN + "?secret=CANARY",
            DSN.replace("https", "http"),
            DSN.replace("@", ":secret@"),
        ):
            env = dict(
                ENV,
                JS_TEST_DSN=dsn,
                JS_APPROVED_DSN_SHA256=hashlib.sha256(dsn.encode()).hexdigest(),
            )
            with self.subTest(dsn_shape=len(dsn)), self.assertRaises(smoke.Refused):
                smoke.approved_dsn(env, HEAD)

    def test_denied_before_child_or_network(self):
        with (
            patch.object(smoke, "actual_head", return_value=HEAD),
            patch.object(smoke.subprocess, "run") as start,
        ):
            with self.assertRaises(smoke.Refused):
                smoke.send(dict(ENV, GITHUB_RUN_ATTEMPT="2"))
            start.assert_not_called()

    def test_sterile_child_and_fixed_output(self):
        env = dict(
            ENV,
            DATABASE_URL="CANARY",
            HEADCOUNTLABS_API_KEY="CANARY",
            SENTRY_DSN="CANARY",
            HTTP_PROXY="CANARY",
            PYTHONPATH="CANARY",
        )
        for result, code in (
            (
                SimpleNamespace(
                    returncode=1, stdout=b"synthetic_ingest_accepted\n", stderr=b"CANARY"
                ),
                0,
            ),
            (SimpleNamespace(returncode=1, stdout=b"CANARY", stderr=b"CANARY"), 1),
            (
                SimpleNamespace(
                    returncode=0, stdout=b"synthetic_ingest_accepted\n", stderr=b"CANARY"
                ),
                1,
            ),
        ):
            with (
                patch.object(smoke, "actual_head", return_value=HEAD),
                patch.object(smoke.subprocess, "run", return_value=result) as start,
                patch("builtins.print") as public,
            ):
                self.assertEqual(smoke.send(env), code)
                passed = start.call_args.kwargs["env"]
                self.assertEqual(set(passed), set(smoke.CONTEXT_KEYS) | {"PATH"})
                self.assertEqual(passed["PATH"], os.defpath)
                self.assertFalse(any("CANARY" in value for value in passed.values()))
                self.assertEqual(
                    public.call_args.args, (smoke.ACCEPTED if code == 0 else smoke.UNCONFIRMED,)
                )


class TestEgress(unittest.TestCase):
    def test_exact_one_post_and_one_resolved_connect(self):
        guard = smoke.OneShot(DSN, HOST, PROJECT)
        with self.assertRaises(smoke.Refused):
            guard.resolve(HOST, 443, lambda *_: self.fail("DNS before valid POST"))
        guard.authorize_post(pool(), "POST", guard.url, kwargs(guard))
        self.assertEqual(guard.attempts, 1)
        with self.assertRaises(smoke.Refused):
            guard.authorize_post(pool(), "POST", guard.url, kwargs(guard))
        with self.assertRaises(smoke.Refused):
            guard.resolve("unexpected.invalid", 443, lambda *_: self.fail("wrong DNS"))
        result = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        self.assertEqual(guard.resolve(HOST, 443, lambda *_: result), result)
        with self.assertRaises(smoke.Refused):
            guard.authorize_connect(SimpleNamespace(family=socket.AF_INET), ("93.184.216.35", 443))
        guard.authorize_connect(SimpleNamespace(family=socket.AF_INET), ("93.184.216.34", 443))
        with self.assertRaises(smoke.Refused):
            guard.authorize_connect(SimpleNamespace(family=socket.AF_INET), ("93.184.216.34", 443))

    def test_wrong_route_tls_retry_and_headers_refused_before_dns(self):
        for change in (
            "wrong_project",
            "wrong_host",
            "wrong_method",
            "no_tls",
            "wrong_ca",
            "no_hostname",
            "ssl_context",
            "retry",
            "redirect",
            "auth",
            "body_read",
        ):
            guard = smoke.OneShot(DSN, HOST, PROJECT)
            method, url, options, request = "POST", guard.url, {}, {}
            if change == "wrong_project":
                url = url.replace("456", "457")
            elif change == "wrong_host":
                url = url.replace(HOST, "other.invalid")
            elif change == "wrong_method":
                method = "GET"
            elif change == "no_tls":
                options = {"cert_reqs": "CERT_NONE"}
            elif change == "wrong_ca":
                options = {"ca_certs": "/tmp/unsafe-ca"}
            elif change == "no_hostname":
                options = {"assert_hostname": False}
            elif change == "ssl_context":
                options = {"ssl_context": object()}
            elif change == "retry":
                request = {"retries": True}
            elif change == "redirect":
                request = {"redirect": True}
            elif change == "auth":
                request = {"headers": {"X-Sentry-Auth": "CANARY"}}
            else:
                request = {"preload_content": True}
            with self.subTest(change=change), self.assertRaises(smoke.Refused):
                guard.authorize_post(pool(**options), method, url, kwargs(guard, **request))
            self.assertEqual(guard.attempts, 0)
            with self.assertRaises(smoke.Refused):
                guard.authorize_post(pool(), "POST", guard.url, kwargs(guard))

    def test_no_raw_payload_or_malformed_envelope(self):
        events = []
        bad = copy.deepcopy(EVENT)
        bad["request"] = {"url": "CANARY"}
        events.append(body(bad))
        bad = copy.deepcopy(EVENT)
        bad["exception"]["values"][0]["value"] = "CANARY"
        events.append(body(bad))
        bad = copy.deepcopy(EVENT)
        bad["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"] = {"secret": "CANARY"}
        events.append(body(bad))
        bad = copy.deepcopy(EVENT)
        bad["exception"]["values"][0]["stacktrace"]["frames"][0]["filename"] = "CANARY"
        events.append(body(bad))
        events.extend([b"CANARY", b"x" * 4097, body(trace="CANARY"), body() + b"\nCANARY"])
        enriched = Envelope(headers={"event_id": EVENT["event_id"]})
        enriched.add_event(EVENT)
        enriched.items[0].headers["filename"] = "CANARY"
        events.append(enriched.serialize())
        for payload in events:
            guard = smoke.OneShot(DSN, HOST, PROJECT)
            with self.assertRaises(smoke.Refused):
                guard.authorize_post(pool(), "POST", guard.url, kwargs(guard, body=payload))
            self.assertEqual(guard.attempts, 0)

    def test_private_multicast_and_wrong_port_dns_results_held(self):
        for address in ("127.0.0.1", "10.0.0.1", "224.0.0.1", "0.0.0.0", "169.254.1.1"):
            guard = smoke.OneShot(DSN, HOST, PROJECT)
            guard.authorize_post(pool(), "POST", guard.url, kwargs(guard))
            with self.assertRaises(smoke.Refused):
                guard.resolve(
                    HOST,
                    443,
                    lambda *_, address=address: [
                        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
                    ],
                )
            self.assertEqual(guard.connect_attempts, 0)


class TestActualChild(unittest.TestCase):
    def test_real_sdk_and_actual_module_with_guarded_fake_http(self):
        # Patch only underlying DNS/socket/request boundaries. The actual SDK,
        # one-shot fence and source_discovery main guard execute unchanged.
        from job_scout.service import sentry_errors

        requests = []
        resolutions = []
        connections = []

        def fake_dns(host, port, *_args, **_kwargs):
            resolutions.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        def fake_connect(_sock, address):
            connections.append(address)

        def fake_request(_pool, method, url, **request):
            requests.append((method, url, request))
            socket.getaddrinfo(HOST, 443)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.connect(("93.184.216.34", 443))
            return SimpleNamespace(status=200, headers={}, close=lambda: None)

        with (
            patch.object(smoke, "actual_head", return_value=HEAD),
            patch.dict(os.environ, ENV, clear=True),
            patch.object(sentry_errors, "_NEXT_ATTEMPT", 0.0),
            patch.object(socket, "getaddrinfo", fake_dns),
            patch.object(socket.socket, "connect", fake_connect),
            patch.object(socket.socket, "connect_ex"),
            patch.object(socket.socket, "sendto"),
            patch.object(socket, "gethostbyname"),
            patch.object(socket, "gethostbyname_ex"),
            patch.object(socket, "gethostbyaddr"),
            patch.object(urllib3.PoolManager, "request", fake_request),
            patch("builtins.print") as public,
        ):
            self.assertEqual(smoke.child(os.environ), 1)
            self.assertEqual(public.call_args.args, (smoke.ACCEPTED,))
        self.assertEqual(len(requests), 1)
        self.assertEqual(resolutions, [(HOST, 443)])
        self.assertEqual(connections, [("93.184.216.34", 443)])
        self.assertEqual(requests[0][0:2], ("POST", f"https://{HOST}/api/{PROJECT}/envelope/"))
        self.assertNotIn(b"synthetic backend proof", requests[0][2]["body"])
        self.assertFalse(sentry_errors._SEND_SLOT.locked())


if __name__ == "__main__":
    unittest.main()
