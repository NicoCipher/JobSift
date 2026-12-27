"""Temporary, separately approved manual read-only exception, not a live issuer."""
import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from job_scout.canonical_display_pin import validate_recipient
from job_scout.canonical_profile_readonly import (
    WORKFLOW,
    CanonicalProfileScope,
    DisplayStage,
    _ignore_stage,
    read_profile_display,
)
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres

REPO = "NicoCipher/JobSift"
REF = "refs/heads/diagnostic/canonical-profile-once-dec27"
OWNER_ID = "155632225"
REPO_ID = "1356268330"
CA = "/etc/ssl/certs/ca-certificates.crt"


def _hold():
    raise ValueError("canonical manual display held") from None


def _pin(env, now, *, _stage=_ignore_stage):
    _stage(DisplayStage.PIN)
    raw = env.get("JOBSIFT_CANONICAL_PIN", "")
    if type(raw) is not str or not raw or len(raw.encode()) > 8192:
        _hold()
    try:
        pin = json.loads(raw)
        if (
            not isinstance(pin, dict)
            or set(pin) != {"run_id", "head_sha", "deadline", "direct_host", "pooler_host", "scope", "recipient", "recipient_sha256"}
            or json.dumps(pin, sort_keys=True, separators=(",", ":"), ensure_ascii=False) != raw
            or hashlib.sha256(raw.encode()).hexdigest() != env.get("JOBSIFT_CANONICAL_PIN_SHA256")
            or env.get("JOBSIFT_CANONICAL_MANUAL_APPROVAL") != "one_read_only_profile"
            or not re.fullmatch(r"[1-9][0-9]{0,15}", pin["run_id"])
            or not re.fullmatch(r"[0-9a-f]{40}", pin["head_sha"])
        ):
            _hold()
        _stage(DisplayStage.CONTEXT)
        fixed = {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
            "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID, "GITHUB_ACTOR_ID": OWNER_ID,
            "GITHUB_REF": REF, "GITHUB_WORKFLOW_REF": f"{REPO}/{WORKFLOW}@{REF}",
            "GITHUB_SHA": pin["head_sha"], "GITHUB_WORKFLOW_SHA": pin["head_sha"],
            "GITHUB_RUN_ID": pin["run_id"], "GITHUB_RUN_ATTEMPT": "1",
        }
        if (
            any(env.get(k) != v for k, v in fixed.items())
            or env.get("GITHUB_ACTOR", "").casefold() != "nicocipher"
            or env.get("GITHUB_TRIGGERING_ACTOR", "").casefold() != "nicocipher"
            or any(name.startswith("PG") for name in env)
            or any(name.startswith("PG") for name in os.environ)
            or any(name in env for name in (
                "GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_APPLICATION_CREDENTIALS", "NEON_DATABASE_URL",
                "HEADCOUNTLABS_API_KEY", "JOBSIFT_NEON_TRANSFER_GUARD",
            ))
        ):
            _hold()
        _stage(DisplayStage.EXPIRY)
        deadline = datetime.fromisoformat(pin["deadline"])
        if (deadline.tzinfo is not UTC or now.tzinfo is not UTC
                or not now + timedelta(seconds=15) < deadline <= now + timedelta(minutes=20)
                or deadline.month != now.month or deadline.year != now.year):
            _hold()
        _stage(DisplayStage.RECIPIENT)
        if pin["recipient_sha256"] != env.get("JOBSIFT_CANONICAL_RECIPIENT_SHA256"):
            _hold()
        validate_recipient(pin["recipient"], pin["recipient_sha256"])
        _stage(DisplayStage.SCOPE)
        scope = CanonicalProfileScope(
            run_id=pin["run_id"], head_sha=pin["head_sha"], attempt=1, **pin["scope"],
        )
        return (pin["direct_host"], pin["pooler_host"]), scope, deadline
    except (KeyError, TypeError, ValueError, OverflowError):
        _hold()


def _target(expected_hosts, dsn):
    # Exact canonical original path only. Independently pin both known
    # endpoint identities. Use the hostname already in the credential URI;
    # never derive or rewrite a pooled/direct host, retry or switch targets.
    if (
        type(expected_hosts) is not tuple or len(expected_hosts) != 2
        or any(type(host) is not str or len(host) > 253 or not re.fullmatch(
            r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host
        ) for host in expected_hosts)
        or expected_hosts[0] == expected_hosts[1]
        or type(dsn) is not str or len(dsn) > 4096
        or not dsn or any(not 33 <= ord(c) <= 126 for c in dsn)
        or re.search(r"%(?![0-9A-Fa-f]{2})", dsn)
        or "#" in dsn
        or not Path(CA).is_file()
    ):
        _hold()
    try:
        u = urlsplit(dsn)
        expected_host = u.hostname
        if (
            u.scheme not in {"postgresql", "postgres"} or expected_host not in expected_hosts
            or u.path != "/jobsift" or u.port not in {None, 5432}
            or u.netloc.count("@") != 1
            or u.netloc.rsplit("@", 1)[1] not in {expected_host, expected_host + ":5432"}
            or not u.username or not u.password
        ):
            _hold()
        username, password = unquote(u.username, errors="strict"), unquote(u.password, errors="strict")
        if username != "neondb_owner" or not password.strip() or any(ord(c) < 32 or ord(c) == 127 for c in password):
            _hold()
        params = parse_qs(u.query, strict_parsing=True, keep_blank_values=True, errors="strict")
        if (
            not set(params) <= {"sslmode", "channel_binding"}
            or any(len(v) != 1 or not v[0] for v in params.values())
            or params.get("sslmode", ["verify-full"])[0] not in {"require", "verify-ca", "verify-full"}
            or params.get("channel_binding", ["prefer"])[0] not in {"prefer", "require"}
        ):
            _hold()
    except (ValueError, UnicodeError):
        _hold()
    return {
        "host": expected_host, "port": 5432, "dbname": "jobsift", "user": username,
        "password": password, "sslmode": "verify-full", "sslrootcert": CA,
        "gssencmode": "disable", "channel_binding": params.get("channel_binding", ["prefer"])[0],
        "autocommit": False, "connect_timeout": 5, "prepare_threshold": None,
    }


def run_once(env, *, clock=lambda: datetime.now(UTC), connect=None, wrap=None, _stage=_ignore_stage):
    """Only a protected, independently approved one-attempt run may call this.

    SQL/result bounds are not a billed-byte cap. No routine activation or
    shared transfer reservation is established by this manual exception.
    """
    _stage(DisplayStage.PIN)
    pinned_raw = env.get("JOBSIFT_CANONICAL_PIN")
    pinned_digest = env.get("JOBSIFT_CANONICAL_PIN_SHA256")
    hosts, scope, deadline = _pin(env, clock(), _stage=_stage)
    _stage(DisplayStage.TARGET)
    target = _target(hosts, env.get("JOBSIFT_CANONICAL_DATABASE_DSN"))
    _stage(DisplayStage.POST_PIN)
    if env.get("JOBSIFT_CANONICAL_PIN") != pinned_raw or env.get("JOBSIFT_CANONICAL_PIN_SHA256") != pinned_digest:
        _hold()
    recipient_pin = json.loads(pinned_raw)
    from job_scout.canonical_profile_readonly import _validate
    from job_scout.operator_transport import transport_key

    _stage(DisplayStage.SCOPE)
    _validate(scope)
    _stage(DisplayStage.AUTHORITY)
    key = env.get("JOBSIFT_PROVISIONING_KEY", "")
    if not isinstance(key, str) or transport_key(key) is None:
        _hold()
    _stage(DisplayStage.DRIVER_SETUP)
    if connect is None and wrap is None:
        from psycopg.rows import dict_row

        from job_scout.storage.postgres import PostgresConnection

        wrap = PostgresConnection
        target["row_factory"] = dict_row
    elif not callable(connect) or not callable(wrap):
        _hold()
    _stage(DisplayStage.PRECONNECT)
    if (clock() + timedelta(seconds=15) >= deadline
            or env.get("JOBSIFT_CANONICAL_PIN") != pinned_raw
            or env.get("JOBSIFT_CANONICAL_PIN_SHA256") != pinned_digest):
        _hold()
    _stage(DisplayStage.DRIVER)
    try:
        raw = connect_postgres(
            "canonical_profile_display", "", legacy_connect=connect,
            manual_env=env, manual_clock=clock, **target,
        )
    except NeonTransferAdmissionHeld:
        _stage(DisplayStage.PRECONNECT)
        raise
    failed = False
    try:
        _stage(DisplayStage.POST_PIN)
        if (env.get("JOBSIFT_CANONICAL_PIN") != pinned_raw
                or env.get("JOBSIFT_CANONICAL_PIN_SHA256") != pinned_digest):
            _hold()
        _stage(DisplayStage.TRANSACTION)
        # No repository constructor or repair. One native read-only transaction.
        raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        raw.execute("SET LOCAL transaction_timeout='10s'")
        raw.execute("SET LOCAL idle_in_transaction_session_timeout='5s'")
        raw.execute("SET LOCAL statement_timeout='2s'")
        raw.execute("SET LOCAL lock_timeout='1s'")
        markers = read_profile_display(
            wrap(raw), scope=scope, raw_key=key, pin_sha256=pinned_digest,
            initialized_transaction=True, recipient=recipient_pin["recipient"],
            recipient_sha256=recipient_pin["recipient_sha256"], _stage=_stage,
        )
        _stage(DisplayStage.ROLLBACK)
        raw.rollback()
    except Exception:  # noqa: BLE001 - preserve first failure category
        failed = True
        raise
    finally:
        try:
            raw.close()
        except Exception:  # noqa: BLE001 - failed close still suppresses all receipts
            if not failed:
                _stage(DisplayStage.CLOSE)
            raise
    _stage(DisplayStage.OUTCOME)
    if (clock() >= deadline or env.get("JOBSIFT_CANONICAL_PIN") != pinned_raw
            or env.get("JOBSIFT_CANONICAL_PIN_SHA256") != pinned_digest):
        _hold()
    return markers


def main():
    stage = DisplayStage.PIN

    def advance(value):
        nonlocal stage
        if type(value) is DisplayStage:
            stage = value

    try:
        markers = run_once(os.environ, _stage=advance)
    except Exception:  # noqa: BLE001 - fixed public failure only, never retry
        raise SystemExit(f"CANONICAL_DISPLAY_HELD_NO_RETRY:{stage.value}") from None
    for marker in markers:
        print(marker)


if __name__ == "__main__":
    main()
