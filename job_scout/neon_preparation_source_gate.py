"""Authenticate the exact prior protected source artifact before preparation.

No artifact download, provider, database or release occurs here. The protected
launcher must independently bind the approved source pin and supply the exact
GitHub archive bytes. GitHub metadata and encrypted bytes both must agree.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api
from job_scout.managed_candidate_preparation import ManagedCandidateApproval
from job_scout.neon_pilot_owner_gate import _owner, _repo
from job_scout.neon_provider_backed_pilot import _digest, _hold
from job_scout.neon_provider_backed_preparation import _scope_valid
from job_scout.neon_transfer_budget import _hex
from job_scout.private_delivery_evidence import MAX_DELIVERY_ENVELOPE_BYTES

_REPO = "/repos/NicoCipher/JobSift"
_WORKFLOW = ".github/workflows/review-source-search.yml"
_ARTIFACT_NAME = "jobsift-continuation-managed-delivery"
_INNER_NAME = _ARTIFACT_NAME + ".enc"
_ENVIRONMENT = "jobsift-index-journal-genesis-dec27"
_ENV_ID = 32291055275
_MAX_ARCHIVE_BYTES = MAX_DELIVERY_ENVELOPE_BYTES + 8192


@dataclass(frozen=True, repr=False)
class PreparationSourcePin:
    workflow_id: int
    job_id: int
    artifact_id: int
    archive_sha256: str


def _positive(value):
    return type(value) is int and 0 < value < 10**19


def _utc_time(value):
    if type(value) is not str:
        _hold()
    result = datetime.fromisoformat(value)
    if result.tzinfo is not UTC:
        _hold()
    return result


def _archive_envelope(archive, expected_sha):
    if type(archive) is not bytes or not 0 < len(archive) <= _MAX_ARCHIVE_BYTES:
        _hold()
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        members = bundle.infolist()
        if len(members) != 1:
            _hold()
        entry = members[0]
        if (
            PurePosixPath(entry.filename).name != _INNER_NAME
            or entry.filename != _INNER_NAME
            or entry.is_dir()
            or entry.flag_bits & 1
            or not 0 < entry.file_size <= MAX_DELIVERY_ENVELOPE_BYTES
        ):
            _hold()
        with bundle.open(entry) as handle:
            envelope = handle.read(MAX_DELIVERY_ENVELOPE_BYTES + 1)
        if len(envelope) != entry.file_size or hashlib.sha256(envelope).hexdigest() != expected_sha:
            _hold()
    return envelope


def authenticate_preparation_source(client, token, *, scope, approval, pin, archive, clock):
    """Return the exact sealed original observation, not a permission to prepare."""
    try:
        transport = client._transport
        before = clock()
        if (
            not _scope_valid(scope, before)
            or type(approval) is not ManagedCandidateApproval
            or type(pin) is not PreparationSourcePin
            or not _positive(approval.run_id)
            or type(approval.attempt) is not int
            or approval.attempt != 1
            or _digest(asdict(approval)) != scope.approval_sha256
            or scope.source_artifact_sha256 != approval.artifact_sha256
            or _digest(asdict(pin)) != scope.source_artifact_pin_sha256
            or not all(_positive(value) for value in (pin.workflow_id, pin.job_id, pin.artifact_id))
            or not _hex(pin.archive_sha256, 64)
            or type(archive) is not bytes
            or not 0 < len(archive) <= _MAX_ARCHIVE_BYTES
            or hashlib.sha256(archive).hexdigest() != pin.archive_sha256
            or not _direct_client(client, transport)
        ):
            _hold()
        envelope = _archive_envelope(archive, approval.artifact_sha256)
        latest = before

        def get(path, array=False):
            nonlocal latest
            now = clock()
            if (
                not _scope_valid(scope, now)
                or now < latest
                or not _direct_client(client, transport)
            ):
                _hold()
            result = _api(client, token, "GET", _REPO + path, array=array, require_uncached=True)
            ended = clock()
            if not _scope_valid(scope, ended) or ended < now:
                _hold()
            latest = ended
            return result

        run = get(f"/actions/runs/{approval.run_id}")
        if (
            run.get("id") != approval.run_id
            or type(run.get("id")) is not int
            or type(run.get("workflow_id")) is not int
            or run["workflow_id"] != pin.workflow_id
            or type(run.get("run_attempt")) is not int
            or run["run_attempt"] != 1
            or run.get("path") not in {_WORKFLOW, _WORKFLOW + "@main"}
            or run.get("head_branch") != "main"
            or run.get("head_sha") != approval.head_sha
            or run.get("event") != "workflow_dispatch"
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or not _repo(run.get("repository"))
            or not _repo(run.get("head_repository"))
            or not _owner(run.get("actor"))
            or not _owner(run.get("triggering_actor"))
            or _utc_time(run.get("updated_at")) > scope.approved_at
        ):
            _hold()
        jobs = get(f"/actions/runs/{approval.run_id}/attempts/1/jobs?per_page=100")
        items = jobs.get("jobs")
        if (
            type(items) is not list
            or jobs.get("total_count") != len(items)
            or not 1 <= len(items) <= 100
        ):
            _hold()
        names = [item.get("name") for item in items]
        ids = [item.get("id") for item in items]
        if (
            len(names) != len(set(names))
            or not all(type(name) is str and name for name in names)
            or not all(_positive(value) for value in ids)
            or len(ids) != len(set(ids))
            or any(item.get("status") != "completed" for item in items)
        ):
            _hold()
        for name, job_id in (
            ("first_journal_preflight", None),
            ("first_journal_source", pin.job_id),
        ):
            matches = [job for job in items if job.get("name") == name]
            if (
                len(matches) != 1
                or matches[0].get("status") != "completed"
                or matches[0].get("conclusion") != "success"
                or type(matches[0].get("id")) is not int
                or (job_id is not None and matches[0]["id"] != job_id)
            ):
                _hold()
        producer = next(job for job in items if job["name"] == "first_journal_source")
        started_at = _utc_time(producer.get("started_at"))
        completed_at = _utc_time(producer.get("completed_at"))
        if not started_at <= completed_at <= _utc_time(run["updated_at"]) <= scope.approved_at:
            _hold()
        # No other mode may have run; skipped workflow jobs are fine.
        if any(
            job.get("name") not in {"first_journal_preflight", "first_journal_source"}
            and job.get("conclusion") != "skipped"
            for job in items
        ):
            _hold()
        reviews = get(f"/actions/runs/{approval.run_id}/approvals", array=True)
        if type(reviews) is not list or len(reviews) != 1:
            _hold()
        review = reviews[0]
        targets = review.get("environments")
        if (
            review.get("state") != "approved"
            or not _owner(review.get("user"))
            or type(targets) is not list
            or len(targets) != 1
            or type(targets[0].get("id")) is not int
            or targets[0]["id"] != _ENV_ID
            or targets[0].get("name") != _ENVIRONMENT
        ):
            _hold()
        artifact = get(f"/actions/artifacts/{pin.artifact_id}")
        linked = artifact.get("workflow_run")
        if (
            type(artifact.get("id")) is not int
            or artifact["id"] != pin.artifact_id
            or artifact.get("name") != _ARTIFACT_NAME
            or artifact.get("expired") is not False
            or artifact.get("digest") != "sha256:" + pin.archive_sha256
            or type(artifact.get("size_in_bytes")) is not int
            or artifact["size_in_bytes"] != len(archive)
            or not started_at
            <= _utc_time(artifact.get("created_at"))
            <= completed_at
            <= scope.approved_at
            <= latest
            < _utc_time(artifact.get("expires_at"))
            or type(linked) is not dict
            or type(linked.get("id")) is not int
            or linked["id"] != approval.run_id
            or type(linked.get("repository_id")) is not int
            or linked["repository_id"] != 1356268330
            or type(linked.get("head_repository_id")) is not int
            or linked["head_repository_id"] != 1356268330
            or linked.get("head_sha") != approval.head_sha
            or linked.get("head_branch") != "main"
        ):
            _hold()
        return envelope
    except Exception:  # noqa: BLE001 -- no metadata, token, archive or client details in public output.
        _hold()
