"""Standalone branch-only JEH feed observation. No production integration.

The externally approved rolling-hour claim and single dispatch are mandatory.
This ephemeral runner's claim is not a shared provider quota ledger. Raw
provider bodies never leave the child; only one exact retained coordinate is
sealed after successful completion. No private key is accepted.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from job_scout.private_link_report import _PRIVATE_FORBIDDEN_ENV
from validation.protected_index_fixture_contract import jeh_feed_once as feed
from validation.protected_index_fixture_contract import jeh_private_listing as codec
from validation.protected_index_fixture_contract.jeh_feed_transport import _STERILE_ENV

WORKFLOW = "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + codec.BRANCH
MAX_REPORT_BYTES = 16 * 1024
_STATUS = frozenset({
    "canonical_listing_retained", "no_canonical_listing", "held", "rate_limited",
    "response_held", "contract_held", "retention_held",
})


def _require(condition):
    if not condition:
        raise ValueError("JEH hosted observation held")


def preflight(env):
    """Validate runner identity and exact approved checkout input, no network."""
    sha, run = env.get("EXPECTED_SHA", ""), env.get("GITHUB_RUN_ID", "")
    _require(env.get("GITHUB_ACTIONS") == "true"
             and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
             and env.get("GITHUB_REPOSITORY") == "NicoCipher/JobSift"
             and env.get("GITHUB_REPOSITORY_ID") == "1356268330"
             and env.get("GITHUB_REF") == codec.BRANCH
             and env.get("GITHUB_WORKFLOW_REF") == WORKFLOW
             and env.get("GITHUB_RUN_ATTEMPT") == "1"
             and env.get("GITHUB_SHA") == sha == env.get("GITHUB_WORKFLOW_SHA")
             and re.fullmatch(r"[1-9][0-9]{0,18}", run) is not None
             and not any(env.get(name) for name in _PRIVATE_FORBIDDEN_ENV)
             and env.get("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") == "sqlite")
    context = codec.HostedListingContext(int(run), 1, codec.BRANCH, sha)
    recipient = env.get("PRIVATE_RECIPIENT", "")
    codec.validate_recipient(recipient, context)
    return context, recipient


def _count(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def aggregate_report(raw, rc, *, mode):
    """Return only fixed categorical/numeric summaries; no child strings."""
    _require(type(raw) is bytes and 1 <= len(raw) <= MAX_REPORT_BYTES
             and type(rc) is int and rc in {0, 2, 3})
    report = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)
    _require(type(report) is dict)
    status, requests = report.get("status"), report.get("index_requests")
    count, canonical = report.get("raw_records"), report.get("canonical_pairs")
    retained = report.get("retained_count")
    _require(type(status) is str and status in _STATUS
             and report.get("mode") == mode and report.get("source") == "jobseveryhour"
             and report.get("scope") == "engineering_feed"
             and report.get("record_cap") is None
             and report.get("response_byte_cap") == feed.MAX_RESPONSE_BYTES
             and report.get("min_feed_interval_seconds") == 3600
             and _count(requests, 1) and _count(retained, 1)
             and type(report.get("mcp_requests")) is int and report["mcp_requests"] == 0
             and type(report.get("employer_requests")) is int and report["employer_requests"] == 0
             and report.get("delivery_authorized") is False
             and report.get("shared_production_quota_proven") is False
             and (count is None or (_count(count, feed.MAX_RESPONSE_BYTES) and requests == 1))
             and report.get("raw_count_confirmed") is (count is not None)
             and (canonical is None or (count is not None and _count(canonical, count))))
    success = status == "canonical_listing_retained"
    _require((rc == 0) is success and retained == int(success))
    if success:
        _require(requests == 1 and count is not None and count > 0
                 and canonical is not None and canonical > 0)
    summary = {
        "status": status, "index_requests": requests, "raw_records": count,
        "canonical_pairs": canonical, "retained_count": retained,
        "record_cap": None, "response_byte_cap": feed.MAX_RESPONSE_BYTES,
        "mcp_requests": 0, "employer_requests": 0,
        "delivery_authorized": False, "shared_production_quota_proven": False,
        "retry_authorized": False, "encrypted_artifact_ready": False,
    }
    reason = report.get("held_reason")
    if type(reason) is str and reason in feed._SAFE_REASONS:
        summary["held_reason"] = reason
    http_status = report.get("http_status")
    if type(http_status) is int and 100 <= http_status <= 599:
        summary["http_status"] = http_status
    return summary


def _private_retained(directory):
    fd = os.open(directory / feed.RETAINED_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600
                 and 1 <= info.st_size <= codec.MAX_PAYLOAD_BYTES)
        raw = stream.read(codec.MAX_PAYLOAD_BYTES + 1)
    return codec.retained_listing_from_bytes(raw)


def _output_path(env):
    parent = Path(env["RUNNER_TEMP"])
    _require(parent.is_absolute() and parent.resolve(strict=True) == parent
             and parent.is_dir() and parent.stat().st_uid == os.getuid())
    target = parent / codec.ARTIFACT
    _require(not os.path.lexists(target))
    return target


def _child(directory):
    return subprocess.run(
        [sys.executable, "-m", "validation.protected_index_fixture_contract.jeh_feed_once",
         "--claim-dir", str(directory), "--execute-direct-one-shot"],
        env=_STERILE_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=15, check=False,
    )


def _execute(env, child, *, mode):
    # Recipient/output validation and exclusive path check precede the only GET.
    context, recipient = preflight(env)
    output = _output_path(env)
    with tempfile.TemporaryDirectory(prefix="jeh-hosted-", dir="/tmp") as raw_dir:
        directory = Path(raw_dir)
        now = datetime.now(UTC)
        claim = {
            "version": "jeh-one-shot-feed-v1", "feed": feed.FEED,
            "claim_id": str(uuid4()), "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
        }
        claim_fd = os.open(directory / feed.CLAIM_FILE,
                           os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(claim_fd, "wb") as handle:
            handle.write(json.dumps(claim).encode("ascii"))
        result = child(directory)
        report = aggregate_report(result.stdout, result.returncode, mode=mode)
        if report["status"] != "canonical_listing_retained":
            return report, result.returncode
        try:
            item = _private_retained(directory)
            envelope = codec.seal_listing(recipient, item, context=context)
            # No plaintext in runner temp. Upload only this exact fixed filename.
            fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(envelope)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:  # noqa: BLE001 - preserve confirmed counts, no raw errors.
            return {**report, "status": "encrypted_retention_held"}, 3
    return {**report, "encrypted_artifact_ready": True}, 0


def main():
    try:
        report, rc = _execute(os.environ, _child, mode="direct_shape_only")
        print(json.dumps(report, sort_keys=True))
        return rc
    except Exception:  # noqa: BLE001 - no raw child/provider/context/path details.
        print('{"status":"held","index_requests":null,"raw_records":null,'
              '"record_cap":null,"mcp_requests":0,"employer_requests":0,'
              '"encrypted_artifact_ready":false,"retry_authorized":false}')
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
