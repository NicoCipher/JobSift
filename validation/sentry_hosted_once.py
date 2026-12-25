"""Branch-only one-shot synthetic Sentry proof. No business operation or data."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import runpy
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = "NicoCipher/JobSift"
REF = "refs/heads/cipher/jobsift-sentry-hosted-once-dec25"
WORKFLOW_REF = REPOSITORY + "/.github/workflows/ci.yml@" + REF
SHA = re.compile(r"[a-f0-9]{40}")
ID = re.compile(r"[1-9][0-9]{0,24}")
PROJECT_ID = re.compile(r"[1-9][0-9]{0,19}")
DIGEST = re.compile(r"[a-f0-9]{64}")
DSN = re.compile(
    r"https://([0-9a-fA-F]{32})@(o[1-9][0-9]{0,19}\.ingest\.de\.sentry\.io)/([1-9][0-9]{0,19})"
)
EVENT_ID = re.compile(r"[a-f0-9]{32}")
CONTEXT_KEYS = (
    "GITHUB_REPOSITORY",
    "GITHUB_EVENT_NAME",
    "GITHUB_REF",
    "GITHUB_WORKFLOW_REF",
    "GITHUB_WORKFLOW_SHA",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_RUN_ID",
    "GITHUB_SHA",
    "JS_APPROVED_RUN_ID",
    "JS_APPROVED_SHA",
    "JS_APPROVED_PROJECT_ID",
    "JS_APPROVED_DSN_SHA256",
    "JS_TEST_DSN",
)
ACCEPTED = "synthetic_ingest_accepted"
UNCONFIRMED = "synthetic_ingest_unconfirmed"
REFUSED = "synthetic_authority_refused"


class Refused(Exception):
    """Fail closed with a static public label only."""


def actual_head() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.strip()


def preflight(env, head):
    if (
        env.get("GITHUB_REPOSITORY") != REPOSITORY
        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or env.get("GITHUB_REF") != REF
        or env.get("GITHUB_WORKFLOW_REF") != WORKFLOW_REF
        or env.get("GITHUB_RUN_ATTEMPT") != "1"
        or not ID.fullmatch(env.get("GITHUB_RUN_ID", ""))
        or not SHA.fullmatch(env.get("GITHUB_SHA", ""))
        or env.get("GITHUB_WORKFLOW_SHA") != env.get("GITHUB_SHA")
        or head != env.get("GITHUB_SHA")
    ):
        raise Refused()


def authority(env, head):
    preflight(env, head)
    if (
        env.get("JS_APPROVED_RUN_ID") != env.get("GITHUB_RUN_ID")
        or env.get("JS_APPROVED_SHA") != head
        or not PROJECT_ID.fullmatch(env.get("JS_APPROVED_PROJECT_ID", ""))
        or not DIGEST.fullmatch(env.get("JS_APPROVED_DSN_SHA256", ""))
    ):
        raise Refused()


def approved_dsn(env, head):
    authority(env, head)
    dsn = env.get("JS_TEST_DSN", "")
    match = DSN.fullmatch(dsn)
    if (
        match is None
        or match[3] != env["JS_APPROVED_PROJECT_ID"]
        or not hmac.compare_digest(
            hashlib.sha256(dsn.encode("ascii")).hexdigest(), env["JS_APPROVED_DSN_SHA256"]
        )
    ):
        raise Refused()
    return dsn, match[2], match[3]


def validate_envelope(body):
    from sentry_sdk.envelope import Envelope

    if type(body) is not bytes or not 1 <= len(body) <= 4096:
        raise Refused()
    envelope = Envelope.deserialize(body)
    event = envelope.get_event()
    if (
        len(envelope.items) != 1
        or envelope.items[0].headers.get("type") != "event"
        or set(envelope.headers) != {"event_id"}
        or not isinstance(event, dict)
        or set(event) != {"event_id", "level", "platform", "exception"}
        or not isinstance(event["event_id"], str)
        or not EVENT_ID.fullmatch(event["event_id"])
        or event["event_id"] != envelope.headers["event_id"]
        or event["level"] != "error"
        or event["platform"] != "python"
        or set(event["exception"]) != {"values"}
        or len(event["exception"]["values"]) != 1
    ):
        raise Refused()
    value = event["exception"]["values"][0]
    if (
        set(value) != {"type", "value", "mechanism", "stacktrace"}
        or value["type"] != "JobSiftBackendError"
        or value["value"] != "unexpected_source_discovery_error"
        or value["mechanism"] != {"type": "generic", "handled": False}
        or value["mechanism"]["handled"] is not False
        or set(value["stacktrace"]) != {"frames"}
    ):
        raise Refused()
    frames = value["stacktrace"]["frames"]
    if not isinstance(frames, list) or not 1 <= len(frames) <= 12:
        raise Refused()
    for frame in frames:
        if (
            set(frame) != {"filename", "lineno", "in_app"}
            or frame["filename"] != "job_scout/source_discovery.py"
            or type(frame["lineno"]) is not int
            or not 1 <= frame["lineno"] <= 100000
            or frame["in_app"] is not True
        ):
            raise Refused()
    # Reject noncanonical serialization, extra item headers, duplicate JSON
    # properties and trailing bytes, including data ignored by the SDK parser.
    clean = Envelope(headers={"event_id": event["event_id"]})
    clean.add_event(event)
    if clean.serialize() != body:
        raise Refused()


class OneShot:
    """Known SDK/HTTP path fence; not a kernel firewall against hostile code."""

    def __init__(self, dsn, host, project):
        from sentry_sdk.utils import Dsn

        self.host = host
        self.url = f"https://{host}/api/{project}/envelope/"
        self.auth = Dsn(dsn).to_auth("sentry.python/3.1.0").to_header()
        self.claimed = False
        self.attempts = 0
        self.dns_attempts = 0
        self.connect_attempts = 0
        self.allowed_addresses = set()
        self.accepted = False

    def authorize_post(self, pool, method, url, kwargs):
        import certifi
        import urllib3

        if self.claimed:
            raise Refused()
        self.claimed = True  # Even malformed input consumes the one opportunity.
        options = pool.connection_pool_kw
        if (
            method != "POST"
            or url != self.url
            or type(pool) is not urllib3.PoolManager
            or getattr(pool, "proxy", None) is not None
            or options.get("cert_reqs") != "CERT_REQUIRED"
            or options.get("ca_certs") != certifi.where()
            or getattr(options.get("timeout"), "total", None) != 1.0
            or any(
                options.get(key) is not None
                for key in (
                    "ssl_context",
                    "assert_hostname",
                    "assert_fingerprint",
                    "cert_file",
                    "key_file",
                    "ca_cert_dir",
                    "ca_cert_data",
                )
            )
            or kwargs.get("retries") is not False
            or kwargs.get("redirect") is not False
            or kwargs.get("preload_content") is not False
            or set(kwargs) != {"body", "headers", "retries", "redirect", "preload_content"}
            or kwargs.get("headers")
            != {"Content-Type": "application/x-sentry-envelope", "X-Sentry-Auth": self.auth}
        ):
            raise Refused()
        try:
            validate_envelope(kwargs["body"])
        except Exception:  # noqa: BLE001 -- malformed/enriched envelope must not reach egress.
            raise Refused() from None
        self.attempts = 1  # Claim before the only request; never reset on failure.

    def resolve(self, host, port, resolver, *args, **kwargs):
        if (
            self.attempts != 1
            or self.dns_attempts != 0
            or host != self.host
            or port not in (443, "443")
        ):
            raise Refused()
        self.dns_attempts = 1
        results = resolver(host, port, *args, **kwargs)
        allowed = set()
        for result in results:
            address = result[4]
            ip = ipaddress.ip_address(address[0])
            if (
                result[0] not in (socket.AF_INET, socket.AF_INET6)
                or address[1] != 443
                or not ip.is_global
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
                or (len(address) == 4 and address[3] != 0)
            ):
                raise Refused()
            allowed.add((address[0], address[1]))
        if not allowed:
            raise Refused()
        self.allowed_addresses = allowed
        return results

    def authorize_connect(self, sock, address):
        if (
            self.attempts != 1
            or self.dns_attempts != 1
            or self.connect_attempts != 0
            or sock.family not in (socket.AF_INET, socket.AF_INET6)
            or tuple(address[:2]) not in self.allowed_addresses
        ):
            raise Refused()
        self.connect_attempts = 1

    def install(self):
        import urllib3

        original_request = urllib3.PoolManager.request
        original_dns = socket.getaddrinfo
        original_connect = socket.socket.connect
        guard = self

        def request(pool, method, url, **kwargs):
            guard.authorize_post(pool, method, url, kwargs)
            response = original_request(pool, method, url, **kwargs)
            guard.accepted = 200 <= response.status < 300
            return response

        def dns(host, port, *args, **kwargs):
            return guard.resolve(host, port, original_dns, *args, **kwargs)

        def connect(sock, address):
            guard.authorize_connect(sock, address)
            return original_connect(sock, address)

        def denied(*_args, **_kwargs):
            raise Refused()

        urllib3.PoolManager.request = request
        socket.getaddrinfo = dns
        socket.socket.connect = connect
        socket.socket.connect_ex = denied
        socket.socket.sendto = denied
        socket.gethostbyname = denied
        socket.gethostbyname_ex = denied
        socket.gethostbyaddr = denied


def child(env):
    # The child only receives exact host context/authority, never provider or DB
    # credentials. Install egress fence before importing operational module.
    dsn, host, project = approved_dsn(env, actual_head())
    sys.path.insert(0, str(ROOT))
    from importlib.metadata import version

    if version("sentry-sdk") != "3.1.0":
        raise Refused()
    guard = OneShot(dsn, host, project)
    guard.install()
    os.environ["JOBSIFT_SENTRY_ENABLED"] = "true"
    os.environ["JOBSIFT_SENTRY_DSN"] = dsn
    os.environ["JOBSIFT_SENTRY_APPROVED_DSN_SHA256"] = env["JS_APPROVED_DSN_SHA256"]
    expected = AssertionError("synthetic backend proof")
    target = str(ROOT / "job_scout" / "source_discovery.py")

    def trace(frame, event, _arg):
        if (
            event == "call"
            and frame.f_code.co_name == "main"
            and frame.f_code.co_filename == target
        ):
            raise expected
        return trace

    try:
        sys.settrace(trace)
        runpy.run_module("job_scout.source_discovery", run_name="__main__")
    except AssertionError as error:
        if error is not expected:
            raise Refused() from None
    else:
        raise Refused()
    finally:
        sys.settrace(None)

    # Preserve expected nonzero synthetic CLI disposition, with only a fixed
    # allowlisted marker; no raw exception, SDK response, identifiers or event.
    print(
        ACCEPTED
        if guard.attempts == guard.connect_attempts == 1 and guard.accepted
        else UNCONFIRMED,
        flush=True,
    )
    return 1


def send(env):
    approved_dsn(env, actual_head())
    sterile = {key: env[key] for key in CONTEXT_KEYS}
    sterile["PATH"] = os.defpath
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "child"],
            env=sterile,
            cwd=ROOT,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        print(UNCONFIRMED)
        return 1
    # Never relay arbitrary child stdout/stderr or exceptions. A missing or
    # unconfirmed receipt is a terminal hold, not permission to repeat it.
    if result.returncode == 1 and result.stdout == (ACCEPTED + "\n").encode():
        print(ACCEPTED)
        return 0
    print(UNCONFIRMED)
    return 1


def main():
    try:
        mode = sys.argv[1]
        if mode == "preflight":
            preflight(os.environ, actual_head())
            print("synthetic_preflight_passed")
        elif mode == "authority":
            authority(os.environ, actual_head())
            print("synthetic_authority_passed")
        elif mode == "send":
            return send(os.environ)
        elif mode == "child":
            return child(os.environ)
        else:
            raise Refused()
        return 0
    except Exception:  # noqa: BLE001 -- raw run metadata/DSN/network errors never reach logs.
        print(REFUSED)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
