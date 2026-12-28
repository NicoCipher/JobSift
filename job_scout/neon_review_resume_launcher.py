"""Exact resume-only protected host, disabled until separately approved."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from job_scout.managed_review_resume import (
    ActivateVerifiedAutomaticApproval,
    RegisteredReviewResumeApproval,
    ResumeReviewApproval,
)
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_preparation_owner_gate import PreparationHostPin
from job_scout.neon_provider_backed_pilot import _hold
from job_scout.neon_provider_pilot_launcher import _CA_FILE, _literal_dial, _now, _record
from job_scout.neon_review_resume_runtime import (
    AUTOMATIC_PREFIX,
    AutomaticActivationProviderScope,
    OneUseAutomaticActivationTagClaim,
    OneUseResumeTagClaim,
    ResolvedReviewResumeProviderScope,
    ResumeMarkerPin,
    ReviewResumeProviderScope,
    _automatic_window,
    _binding_identity_digest,
    _review_window,
    activate_provider_backed_automatic,
    resume_provider_backed_review,
    verify_automatic_owner_run,
    verify_resume_owner_run,
)
from job_scout.storage.postgres_connect import connect_counted_resume_relay


def _dns_addresses(host):
    # A fixed subprocess bounds the system resolver call. It never opens a
    # database connection and cannot return a URL, port or alternate target.
    command = """import json,socket,sys
rows=socket.getaddrinfo(sys.argv[1],5432,socket.AF_UNSPEC,socket.SOCK_STREAM,socket.IPPROTO_TCP)
print(json.dumps([[family,kind,protocol,address] for family,kind,protocol,_,address in rows]))"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", command, host],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={},  # Never pass protected credentials to the resolver subprocess.
        timeout=5,
    )
    if not 0 < len(result.stdout) <= 8192:
        _hold()
    return json.loads(result.stdout)


def _resolved_dial(scope, binding):
    if (
        type(scope) is not ResolvedReviewResumeProviderScope
        or _binding_identity_digest(binding) != scope.binding_identity_sha256
        or _review_window(scope) is None
    ):
        _hold()
    return _resolved_target_dial(binding)


def _automatic_resolved_dial(scope,binding):
    if (type(scope) is not AutomaticActivationProviderScope
            or _binding_identity_digest(binding)!=scope.binding_identity_sha256
            or _automatic_window(scope) is None):
        _hold()
    return _resolved_target_dial(binding)


def _resolved_target_dial(binding):
    host = binding.target.host
    if host != host.lower() or not host.endswith(".neon.tech") or "-pooler" in host:
        _hold()
    rows = _dns_addresses(host)
    if type(rows) is not list or not 0 < len(rows) <= 32:
        _hold()
    addresses = set()
    for row in rows:
        if type(row) is not list or len(row) != 4:
            _hold()
        family, kind, protocol, address = row
        if (
            family not in (socket.AF_INET, socket.AF_INET6)
            or kind != socket.SOCK_STREAM
            or protocol != socket.IPPROTO_TCP
            or type(address) is not list
            or len(address) != (2 if family == socket.AF_INET else 4)
            or address[1] != 5432
            or (family == socket.AF_INET6 and address[2:] != [0, 0])
        ):
            _hold()
        ip = ipaddress.ip_address(address[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_loopback
            or str(ip) != address[0]
            or ip.version != (4 if family == socket.AF_INET else 6)
            or getattr(ip, "ipv4_mapped", None) is not None
        ):
            _hold()
        addresses.add(ip)
    # No alternate address or DNS on retry. The existing literal dial and
    # native verify-full TLS still use the independently pinned exact hostname.
    address = str(min(addresses, key=lambda ip: (ip.version, int(ip))))
    pin = SimpleNamespace(upstream_ip_sha256=hashlib.sha256(address.encode()).hexdigest())
    return _literal_dial(pin, host, address)


def run_protected_resume(env, *, clock=_now):
    try:
        if (
            env.get("JOBSIFT_NEON_RESUME_ENABLED") != "true"
            or env.get(AUTOMATIC_PREFIX+"_ENABLED")=="true"
            or env.get("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        ):
            _hold()
        raw_scope = env.get("JOBSIFT_NEON_RESUME_SCOPE")
        if type(raw_scope) is not str or not 0 < len(raw_scope.encode()) <= 16_384:
            _hold()
        scope_model = (
            ResolvedReviewResumeProviderScope
            if "resolution_policy_sha256" in json.loads(raw_scope)
            else ReviewResumeProviderScope
        )
        scope = _record(raw_scope, scope_model, ("approved_at", "deadline"))
        raw_approval = env.get("JOBSIFT_NEON_RESUME_APPROVAL")
        if type(raw_approval) is not str or not 0 < len(raw_approval.encode()) <= 16_384:
            _hold()
        action = json.loads(raw_approval)["action"]
        if action == "resume_review_one":
            approval_model = ResumeReviewApproval
        elif action == "resume_registered_review_one":
            approval_model = RegisteredReviewResumeApproval
        else:
            _hold()
        # The existing exact schema and canonical JSON parser rejects unknown,
        # duplicate, malformed and mixed legacy/registered action records.
        approval = _record(raw_approval, approval_model, ("expires_at",))
        host_pin = _record(env.get("JOBSIFT_NEON_RESUME_HOST_PIN"), PreparationHostPin, ())
        marker_pin = _record(env.get("JOBSIFT_NEON_RESUME_MARKER_PIN"), ResumeMarkerPin, ())
        with httpx.Client(
            transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
        ) as github:
            authorize = verify_resume_owner_run(
                github, env, scope=scope, approval=approval, host=host_pin, clock=clock
            )
            if authorize(scope, approval) is not True:
                _hold()
            # Reuse only stable dedicated prep DB/meter/App identity, not
            # preparation/release action credentials or any source key.
            host = env.get("JOBSIFT_NEON_PREP_DB_HOST")
            if type(host) is not str:
                _hold()
            if type(scope) is ResolvedReviewResumeProviderScope:
                if env.get("JOBSIFT_NEON_PREP_UPSTREAM_IP"):
                    _hold()  # Distinct explicit mode, no fallback or shadowed address.
                dial = None
                prepare_resolved_dial = lambda binding: _resolved_dial(scope, binding)
            else:
                dial = _literal_dial(scope, host, env.get("JOBSIFT_NEON_PREP_UPSTREAM_IP"))
                prepare_resolved_dial = None
            claim = OneUseResumeTagClaim(
                client=github,
                env=env,
                pin=marker_pin,
                approval=approval,
                authorize=authorize,
                clock=clock,
            )

            def load_binding():
                return CountedDatabaseBinding(
                    RelayTarget(host, 5432),
                    env.get("JOBSIFT_NEON_PREP_DB_NAME"),
                    env.get("JOBSIFT_NEON_PREP_DB_ROLE"),
                    env.get("JOBSIFT_NEON_PREP_DATABASE_DSN"),
                    _CA_FILE,
                )

            with httpx.Client(
                transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
            ) as meter:
                return resume_provider_backed_review(
                    scope=scope,
                    approval=approval,
                    recipient=env.get("JOBSIFT_NEON_RESUME_RECEIPT_RECIPIENT"),
                    authorize=authorize,
                    consume_once=claim,
                    meter_client=meter,
                    meter_api_key=env.get("JOBSIFT_NEON_PREP_METER_KEY"),
                    load_binding=load_binding,
                    dial=dial,
                    driver=connect_counted_resume_relay,
                    clock=clock,
                    prepare_resolved_dial=prepare_resolved_dial,
                )
    except Exception:  # noqa: BLE001 -- never expose private configuration or result.
        _hold()



def _automatic_event(env):
    # The two action paths may share the same protected environment, not
    # dispatch permission. Validate actual first-run event selection before
    # reading the new action-specific private approval.
    from job_scout.publication_grant_policy import _unique
    path=Path(env.get("GITHUB_EVENT_PATH",""))
    if not path.is_absolute() or not path.is_file() or path.stat().st_size>64*1024:
        _hold()
    event=json.loads(path.read_text(),object_pairs_hook=_unique)
    if (type(event) is not dict or type(event.get("inputs")) is not dict
            or event["inputs"].get("owner_automatic")!="true"
            or event["inputs"].get("owner_resume") not in (None,"false")):
        _hold()


def run_protected_automatic_activation(env,*,clock=_now):
    try:
        if (env.get(AUTOMATIC_PREFIX+"_ENABLED")!="true"
                or env.get("JOBSIFT_NEON_RESUME_ENABLED")=="true"
                or env.get("JOBSIFT_NEON_TRANSFER_GUARD")!="true"):
            _hold()
        _automatic_event(env)
        scope=_record(env.get(AUTOMATIC_PREFIX+"_SCOPE"),AutomaticActivationProviderScope,("approved_at","deadline","resource_observed_at","resource_metadata_updated_at"))
        approval=_record(env.get(AUTOMATIC_PREFIX+"_APPROVAL"),ActivateVerifiedAutomaticApproval,("expires_at",))
        host_pin=_record(env.get(AUTOMATIC_PREFIX+"_HOST_PIN"),PreparationHostPin,())
        marker_pin=_record(env.get(AUTOMATIC_PREFIX+"_MARKER_PIN"),ResumeMarkerPin,())
        with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as github:
            authorize=verify_automatic_owner_run(github,env,scope=scope,approval=approval,host=host_pin,clock=clock)
            if authorize(scope,approval) is not True:
                _hold()
            host=env.get("JOBSIFT_NEON_PREP_DB_HOST")
            if type(host) is not str or env.get("JOBSIFT_NEON_PREP_UPSTREAM_IP"):
                _hold()
            claim=OneUseAutomaticActivationTagClaim(client=github,env=env,pin=marker_pin,
                approval=approval,authorize=authorize,clock=clock)
            def load_binding():
                return CountedDatabaseBinding(RelayTarget(host,5432),env.get("JOBSIFT_NEON_PREP_DB_NAME"),
                    env.get("JOBSIFT_NEON_PREP_DB_ROLE"),env.get("JOBSIFT_NEON_PREP_DATABASE_DSN"),_CA_FILE)
            with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as meter:
                return activate_provider_backed_automatic(scope=scope,approval=approval,
                    recipient=env.get(AUTOMATIC_PREFIX+"_RECEIPT_RECIPIENT"),authorize=authorize,consume_once=claim,
                    meter_client=meter,meter_api_key=env.get("JOBSIFT_NEON_PREP_METER_KEY"),load_binding=load_binding,
                    dial=None,driver=connect_counted_resume_relay,clock=clock,
                    prepare_resolved_dial=lambda binding:_automatic_resolved_dial(scope,binding))
    except Exception:  # noqa: BLE001 -- no private configuration or result.
        _hold()


def main():
    try:
        automatic=os.environ.get(AUTOMATIC_PREFIX+"_ENABLED")=="true"
        encrypted,counted=(run_protected_automatic_activation(os.environ) if automatic else run_protected_resume(os.environ))
        if (
            type(encrypted) is not bytes
            or not encrypted
            or type(counted) is not int
            or counted <= 0
        ):
            _hold()
        output=Path(os.environ["RUNNER_TEMP"])/(
            "jobsift-automatic-active-control.enc" if automatic else "jobsift-review-active-control.enc")
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)
        print("One counted automatic profile activated; encrypted active control retained."
            if automatic else "One counted review profile activated; encrypted active control retained.")
        print("Counted transport bytes:", counted)
    except Exception:  # noqa: BLE001 -- no retry even after uncertain commit or receipt.
        print("Protected automatic activation held; no retry authorized."
            if os.environ.get(AUTOMATIC_PREFIX+"_ENABLED")=="true"
            else "Protected review activation held; no retry authorized.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
