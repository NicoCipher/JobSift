"""Owner-invoked credential comparisons, never admission, transfer or source.

Only a static PASS/MISMATCH/HELD result may leave this module's CLI.
The two jobs have separate environments and never receive the other key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcount_standing_runtime_binding import extract_standing_setup_archive
from job_scout.headcount_standing_runtime_custody import read_runtime_environment_metadata
from job_scout.headcount_standing_runtime_setup import _download_exact_archive
from job_scout.headcount_standing_setup import open_standing_setup_bundle
from job_scout.index_journal_genesis import _api, _require
from job_scout.index_recurring_run_scope import OWNER_ID, REPOSITORY, REPOSITORY_ID
from job_scout.publication_grant_policy import _unique

WORKFLOW = ".github/workflows/credential-preflight.yml"
ORIGINAL_ENV = "jobsift-index-journal-genesis-dec27"
ORIGINAL_ENV_ID = 32291055275
ORIGINAL = {
    "setup_run_id": 52379063025,
    "setup_artifact_id": 18084194414,
    "setup_head": "0c532f14043708dffae085f709dfc3d35d5f6cb9",
    "setup_archive_sha256": "1a6369785cde1d1d0250066dd4804227dad537fb2aa7a6acf78eb7640f94fc28",
}
_SHA40 = re.compile(r"[a-f0-9]{40}\Z")
_SHA64 = re.compile(r"[a-f0-9]{64}\Z")
_MODES = {"writer-pem", "original-aead", "both"}
_JOB_NAMES = {"writer-pem": "Saved writer fingerprint only", "original-aead": "Original AEAD authentication only"}


def _time(value):
    at = datetime.fromisoformat(value)
    _require(at.tzinfo is UTC)
    return at


def _request(env, job):
    _require(job in _JOB_NAMES and env.get("GITHUB_JOB") == job)
    path = Path(env["GITHUB_EVENT_PATH"])
    _require(path.is_absolute() and path.is_file() and 0 < path.stat().st_size <= 65536)
    request = json.loads(path.read_text(), object_pairs_hook=_unique)["inputs"]
    _require(type(request) is dict and set(request) == {"check", "expected_head", "writer_fingerprint_pin"})
    _require(request["check"] in _MODES and request["check"] in {job, "both"}
             and _SHA40.fullmatch(request["expected_head"]) is not None
             and request["expected_head"] == env.get("GITHUB_SHA") == env.get("GITHUB_WORKFLOW_SHA"))
    pin = request["writer_fingerprint_pin"]
    _require(type(pin) is str and ((request["check"] == "original-aead" and pin == "")
                or (request["check"] != "original-aead" and _SHA64.fullmatch(pin) is not None and pin != "0"*64)))
    # Never have another operational credential available in this process.
    _require(not any(env.get(k) for k in ("HEADCOUNTLABS_API_KEY", "NEON_DATABASE_URL", "DATABASE_URL",
                 "GOOGLE_SERVICE_ACCOUNT_JSON", "JOBSIFT_INDEX_WRITER_APP_PEM", "JOBSIFT_INDEX_JOURNAL_AEAD_KEY",
                 "JOBSIFT_NEON_PREP_DATABASE_DSN", "JOBSIFT_NEON_PREP_METER_KEY")))
    _require(env.get("CHECK_RECURRING_ENABLED", "") in {"", "false"}
             and env.get("CHECK_TRANSFER_GUARD") == "true"
             and not env.get("CHECK_AEAD" if job == "writer-pem" else "CHECK_PEM"))
    return request


def _verify_current(client, env, request, job, now):
    _require(type(now) is datetime and now.tzinfo is UTC
             and env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
             and env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REPOSITORY_ID") == str(REPOSITORY_ID)
             and env.get("GITHUB_REPOSITORY_OWNER_ID") == env.get("GITHUB_ACTOR_ID") == str(OWNER_ID)
             and env.get("GITHUB_ACTOR") == env.get("GITHUB_TRIGGERING_ACTOR") == "NicoCipher"
             and env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_RUN_ATTEMPT") == "1"
             and env.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{WORKFLOW}@refs/heads/main")
    run = env.get("GITHUB_RUN_ID", "")
    _require(run.isascii() and run.isdecimal() and 1 <= len(run) <= 19 and not run.startswith("0"))
    head = request["expected_head"]
    token = env.get("GITHUB_TOKEN", "")
    _require(bool(token))
    record = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/runs/{run}", require_uncached=True)
    _require(record.get("id") == int(run) and record.get("run_attempt") == 1
             and record.get("event") == "workflow_dispatch" and record.get("head_branch") == "main"
             and record.get("path") == WORKFLOW and record.get("head_sha") == head
             and record.get("status") == "in_progress"
             and record.get("repository", {}).get("id") == REPOSITORY_ID
             and record.get("head_repository", {}).get("id") == REPOSITORY_ID
             and record.get("actor", {}).get("id") == OWNER_ID
             and record.get("triggering_actor", {}).get("id") == OWNER_ID)
    created = _time(record["created_at"])
    _require(created <= now < created + timedelta(minutes=30))
    ref = _api(client, token, "GET", f"/repos/{REPOSITORY}/git/ref/heads/main", require_uncached=True)
    _require(ref.get("ref") == "refs/heads/main" and ref.get("object", {}).get("sha") == head)
    jobs = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/runs/{run}/attempts/1/jobs?per_page=10",
                require_uncached=True)
    _require(type(jobs.get("jobs")) is list and jobs.get("total_count") == len(jobs["jobs"]) <= 2)
    active = [j for j in jobs["jobs"] if j.get("name") == _JOB_NAMES[job]]
    _require(len(active) == 1 and active[0].get("status") == "in_progress"
             and active[0].get("run_id") == int(run) and active[0].get("run_attempt") == 1
             and active[0].get("head_sha") == head)
    if job == "original-aead":
        approvals = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/runs/{run}/approvals",
                         array=True, require_uncached=True)
        _require(type(approvals) is list and len(approvals) == 1)
        approval = approvals[0]
        environments = approval.get("environments")
        _require(approval.get("state") == "approved" and approval.get("user", {}).get("id") == OWNER_ID
                 and type(environments) is list and len(environments) == 1
                 and environments[0].get("id") == ORIGINAL_ENV_ID and environments[0].get("name") == ORIGINAL_ENV)
    else:
        read_runtime_environment_metadata(client, token)
    return created


def _pem_status(pem, expected_pin):
    """Compare only a secondary hash of the official public fingerprint."""
    if type(pem) is not str or not 0 < len(pem.encode()) <= 16384:
        return "HELD"
    try:
        private = serialization.load_pem_private_key(pem.encode(), password=None)
        if not isinstance(private, rsa.RSAPrivateKey) or private.key_size < 2048:
            return "HELD"
        der = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        actual = hashlib.sha256(hashlib.sha256(der).digest()).hexdigest()
        return "PASS" if hmac.compare_digest(actual, expected_pin) else "MISMATCH"
    except Exception:  # noqa: BLE001 -- never emit key parser diagnostics.
        return "HELD"


def _original_archive(client, token):
    """Independently authenticate exact successful original run and artifact."""
    run_id, artifact_id = ORIGINAL["setup_run_id"], ORIGINAL["setup_artifact_id"]
    record = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/runs/{run_id}", require_uncached=True)
    _require(record.get("id") == run_id and record.get("run_attempt") == 1
             and record.get("event") == "workflow_dispatch" and record.get("path") == ".github/workflows/review-source-search.yml"
             and record.get("head_branch") == "main" and record.get("head_sha") == ORIGINAL["setup_head"]
             and record.get("status") == "completed" and record.get("conclusion") == "success"
             and record.get("repository", {}).get("id") == REPOSITORY_ID
             and record.get("head_repository", {}).get("id") == REPOSITORY_ID
             and record.get("actor", {}).get("id") == OWNER_ID and record.get("triggering_actor", {}).get("id") == OWNER_ID)
    artifact = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/artifacts/{artifact_id}", require_uncached=True)
    origin = artifact.get("workflow_run", {})
    _require(artifact.get("id") == artifact_id and artifact.get("name") == "jobsift-standing-free-only-setup"
             and artifact.get("digest") == "sha256:" + ORIGINAL["setup_archive_sha256"]
             and artifact.get("expired") is False and artifact.get("size_in_bytes") == 2893
             and origin.get("id") == run_id and origin.get("repository_id") == REPOSITORY_ID
             and origin.get("head_repository_id") == REPOSITORY_ID and origin.get("head_branch") == "main"
             and origin.get("head_sha") == ORIGINAL["setup_head"]
             and _time(record["created_at"]) <= _time(artifact["created_at"]) <= _time(record["updated_at"]))
    return _download_exact_archive(client, token, ORIGINAL)


def _aead_status(archive, encoded_key):
    try:
        _require(type(encoded_key) is str)
        key = base64.b64decode(encoded_key, validate=True)
        _require(len(key) == 32 and base64.b64encode(key).decode() == encoded_key)
        envelope, digest = extract_standing_setup_archive(archive, expected_archive_sha256=ORIGINAL["setup_archive_sha256"])
        # Retain no opened policy, digest or receipt.
        open_standing_setup_bundle(envelope, expected_sha256=digest, checkpoint_key=key, source_head=ORIGINAL["setup_head"])
        return "PASS"
    except Exception:  # noqa: BLE001 -- no distinction that could expose private diagnostics.
        return "HELD"


def run_check(env, *, client, clock=lambda: datetime.now(UTC)):
    try:
        job = env.get("GITHUB_JOB")
        request = _request(env, job)
        _require(verify_source_checkout(env, at_approved_checkout=True, before_install=False) == request["expected_head"])
        created = _verify_current(client, env, request, job, clock())
        if job == "writer-pem":
            result = _pem_status(env.get("CHECK_PEM", ""), request["writer_fingerprint_pin"])
        else:
            archive = _original_archive(client, env["GITHUB_TOKEN"])
            result = _aead_status(archive, env.get("CHECK_AEAD", ""))
        _require(created <= clock() < created + timedelta(minutes=30))
        return result
    except Exception:  # noqa: BLE001 -- no secret/raw network or policy diagnostics.
        return "HELD"


def main():
    with httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False, follow_redirects=False) as client:
        result = run_check(os.environ, client=client)
    print(result)
    if result != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
