"""Dedicated manual prepared-receipt pilot launcher; no source or scheduling.

This file is preparation only. Without the exact owner-approved protected
run, private prepared evidence and current tag policy it cannot claim a ref,
load runtime credentials, open the counted connection, or write a Sheet.
Only a separate candidate-specific approval can make a future invocation live.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import tempfile
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

import httpx

from job_scout.managed_receipt_release import ManagedReleaseApproval, StaticAutomaticReleaseApproval
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_github_journal_transport import _bad_constant, _unique
from job_scout.neon_pilot_owner_gate import release_owner_approved_provider_pilot
from job_scout.neon_provider_backed_pilot import (
    DirectNativePilotApproval,
    DirectNativePilotScope,
    PreparedPilotEvidence,
    ProviderPilotScope,
    StaticPreparedPilotEvidence,
    _hold,
)
from job_scout.storage.postgres_connect import connect_counted_provider_relay

_CA_FILE = '/etc/ssl/certs/ca-certificates.crt'


def _now():
    return datetime.now(UTC)


def _record(raw, model, time_fields):
    try:
        if type(raw) is not str or not 0 < len(raw.encode()) <= 16_384:
            _hold()
        data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
        if (type(data) is not dict or set(data) != {field.name for field in fields(model)}
                or json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True) != raw):
            _hold()
        for key in time_fields:
            value = data[key]
            if type(value) is not str:
                _hold()
            at = datetime.fromisoformat(value)
            if at.tzinfo is not UTC or at.isoformat() != value:
                _hold()
            data[key] = at
        return model(**data)
    except Exception:  # noqa: BLE001 -- no private runtime record in exceptions.
        _hold()


def _literal_dial(scope, expected_host, raw_ip):
    """Exact independently pinned IP, one socket, no DNS/fallback/retry.

    TLS is still native libpq verify-full against the independently bound
    Neon hostname/CA through the existing loopback transport. The host must
    verify the selected public IP belongs to that same endpoint before pinning.
    """
    address = ipaddress.ip_address(raw_ip)
    if (str(address) != raw_ip or not address.is_global or address.is_multicast
            or hashlib.sha256(raw_ip.encode()).hexdigest() != scope.upstream_ip_sha256):
        _hold()
    lock = Lock()
    used = False

    def dial(target, timeout):
        nonlocal used
        with lock:
            if used:
                _hold()
            used = True
        if target != RelayTarget(expected_host, 5432) or timeout <= 0:
            _hold()
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        client = socket.socket(family, socket.SOCK_STREAM)
        try:
            client.settimeout(timeout)
            client.connect((raw_ip, 5432) if family == socket.AF_INET else (raw_ip, 5432, 0, 0))
            return client
        except BaseException:
            client.close()
            raise

    return dial


def _validate_google_service_account(raw, scope):
    """Require the one independently pinned first-party Google worker identity."""
    try:
        if type(raw) is not str or not 0 < len(raw.encode()) <= 64 * 1024:
            _hold()
        data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
        required = {'type', 'project_id', 'private_key_id', 'private_key', 'client_email', 'client_id', 'token_uri'}
        optional = {'auth_uri', 'auth_provider_x509_cert_url', 'client_x509_cert_url', 'universe_domain'}
        if type(data) is not dict or not required <= set(data) or set(data) - required - optional:
            _hold()
        if (any(type(value) is not str or not value for value in data.values())
                or data['type'] != 'service_account' or data['token_uri'] != 'https://oauth2.googleapis.com/token'
                or data.get('universe_domain', 'googleapis.com') != 'googleapis.com'
                or data.get('auth_uri', 'https://accounts.google.com/o/oauth2/auth') != 'https://accounts.google.com/o/oauth2/auth'
                or data.get('auth_provider_x509_cert_url', 'https://www.googleapis.com/oauth2/v1/certs')
                    != 'https://www.googleapis.com/oauth2/v1/certs'
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]*@[a-z0-9][a-z0-9-]*\.iam\.gserviceaccount\.com', data['client_email'])
                or hashlib.sha256(data['client_email'].encode()).hexdigest() != scope.google_principal_sha256):
            _hold()
        if ('client_x509_cert_url' in data and not data['client_x509_cert_url'].startswith(
                'https://www.googleapis.com/robot/v1/metadata/x509/')):
            _hold()
        return data
    except Exception:  # noqa: BLE001 -- never expose private credential contents.
        _hold()


def run_protected_pilot(env, *, clock=_now):
    """No arbitrary handler/authorize/dial selection from a workflow input."""
    # Empty prepared environment stays held before any external operation.
    if env.get('JOBSIFT_NEON_PILOT_ENABLED') != 'true':
        _hold()
    # Both wire records are independently pinned by the same owner gate.
    # Never interpret a managed Review record as a static automatic approval.
    raw_approval = env.get('JOBSIFT_NEON_PILOT_RECEIPT')
    if type(raw_approval) is not str or not 0 < len(raw_approval.encode()) <= 16_384:
        _hold()
    shape = json.loads(raw_approval, object_pairs_hook=_unique, parse_constant=_bad_constant)
    if type(shape) is not dict:
        _hold()
    direct = shape.get("action") == "native-source-deliver-one"
    static = shape.get("delivery_mode") == "static-auto-v1"
    if direct and static:
        _hold()
    scope = _record(env.get('JOBSIFT_NEON_PILOT_SCOPE'), DirectNativePilotScope if direct else ProviderPilotScope,
                    ('approved_at', 'deadline'))
    approval = _record(raw_approval, DirectNativePilotApproval if direct else
                       StaticAutomaticReleaseApproval if static else ManagedReleaseApproval,
                       ('expires_at', 'issued_at') if static or direct else ('expires_at',))
    if direct:
        if env.get('JOBSIFT_NEON_PILOT_PREPARED_EVIDENCE') not in (None, ""):
            _hold()
        evidence = None
    else:
        evidence = _record(env.get('JOBSIFT_NEON_PILOT_PREPARED_EVIDENCE'),
                           StaticPreparedPilotEvidence if static else PreparedPilotEvidence,
                           ('published_at', 'verified_at', 'proof_expires_at', 'observation_expires_at'))
    host = env.get('JOBSIFT_NEON_PILOT_DB_HOST')
    if (static or direct) and (env.get("JOBSIFT_NEON_PILOT_DB_NAME") != "jobsift"
                   or env.get("JOBSIFT_NEON_PILOT_DB_ROLE") != "jobsift_owner"
                   or type(scope.max_bytes) is not int or not 0 < scope.max_bytes <= 1_000_000):
        _hold()
    if type(host) is not str:
        _hold()
    dial = _literal_dial(scope, host, env.get('JOBSIFT_NEON_PILOT_UPSTREAM_IP'))
    # Both clients enforce direct certificate-verified HTTPS with no retries,
    # ambient proxies, cookie/auth state, or follow-redirects.
    with tempfile.TemporaryDirectory(prefix='jobsift-owner-pilot-') as scratch, \
            httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as github, \
            httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as meter:
        original_google = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')

        def load_binding():
            # Called only after the exact owner gate, Free/transfer checks and
            # durable one-use claim. This does not contact Google or Neon.
            raw = env.get('JOBSIFT_NEON_PILOT_GOOGLE_JSON')
            _validate_google_service_account(raw, scope)
            secret_file = Path(scratch) / 'google.json'
            fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(raw)
            os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = str(secret_file)
            return CountedDatabaseBinding(RelayTarget(host, 5432), env.get('JOBSIFT_NEON_PILOT_DB_NAME'),
                env.get('JOBSIFT_NEON_PILOT_DB_ROLE'), env.get('JOBSIFT_NEON_PILOT_DATABASE_DSN'), _CA_FILE)

        try:
            return release_owner_approved_provider_pilot(scope=scope, approval=approval, prepared_evidence=evidence,
                github_client=github, meter_client=meter, env=env, clock=clock, load_binding=load_binding,
                dial=dial, driver=connect_counted_provider_relay)
        finally:
            if original_google is None:
                os.environ.pop('GOOGLE_APPLICATION_CREDENTIALS', None)
            else:
                os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = original_google


def main():
    try:
        result = run_protected_pilot(os.environ)
        # Only redacted count fields, never the returned private result object.
        print('Provider-backed manual pilot complete:', result['confirmed_rows'], 'confirmed row')
        print('Counted transport bytes:', result['counted_transport_bytes'])
    except Exception:  # noqa: BLE001 -- no traceback/private record in public logs.
        print('Provider-backed manual pilot held; no retry authorized.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
