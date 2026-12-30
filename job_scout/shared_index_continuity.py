"""Protected continuity contract for the existing guarded hold path only.

The owner rule is procedural: pause all sourcing before any covered change,
then independently reconcile and re-attest. It is not an automatic restore
witness, and neither a policy nor this isolated evidence grants live authority.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE

_PAUSE_BEFORE = {"account", "key", "other_consumer", "database_restore", "database_import", "connection"}
_POLICY_FIELDS = {"version", "publication", "continuity"}
_CONTINUITY_FIELDS = {
    "version", "mode", "namespace", "epoch", "valid_from", "valid_until", "database", "account_evidence_at",
    "pause_before", "all_source_modes_held", "baseline",
}
_DATABASE_FIELDS = {"project_id", "branch_id", "root_created_at", "last_reset_at"}
_BASELINE_FIELDS = {"status", "sha256", "reconciled_at"}


@dataclass(frozen=True)
class ContinuityPolicy:
    """Protected policy values never printed or emitted as a public report."""

    digest: str = field(repr=False)
    recurring: bytes = field(repr=False)
    namespace: str
    epoch: str = field(repr=False)
    valid_from: datetime
    valid_until: datetime
    project_id: str = field(repr=False)
    branch_id: str = field(repr=False)
    root_created_at: datetime
    last_reset_at: datetime | None
    account_evidence_at: datetime
    baseline_sha256: str | None = field(repr=False)
    baseline_reconciled_at: datetime | None

    @property
    def pending(self) -> bool:
        return self.baseline_sha256 is None


@dataclass(frozen=True)
class IndependentContinuityEvidence:
    """Externally verified inputs to an isolated test, never self-attested.

    A future protected adapter must independently obtain each observation.
    There is no live constructor. No account ID or key fingerprint is stored.
    """

    policy_digest: str = field(repr=False)
    namespace: str
    epoch: str = field(repr=False)
    project_id: str = field(repr=False)
    branch_id: str = field(repr=False)
    root_created_at: datetime
    last_reset_at: datetime | None
    account_evidence_at: datetime
    baseline_sha256: str = field(repr=False)
    baseline_reconciled_at: datetime
    observed_at: datetime
    original_slot_scope: str = field(repr=False)
    existing_account_owner_verified: bool
    existing_key_unchanged_verified: bool
    free_paid_off_verified: bool
    all_other_consumers_reconciled: bool
    connection_unchanged_verified: bool
    restore_and_import_unchanged_verified: bool
    prior_and_pending_charges_reconciled: bool
    other_source_charges_reconciled: bool
    all_source_modes_externally_paused: bool
    reserve_at_least_one_gb_verified: bool


def _fail():
    raise ValueError("shared quota continuity policy unavailable")


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        _fail()
    return value.astimezone(UTC)


def _timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        _fail()
    return datetime.fromisoformat(value).astimezone(UTC)


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None and value != "0" * 64


def _uuid(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail()
        result[key] = value
    return result


def load_continuity_policy(raw: bytes, digest: str, *, now: datetime) -> ContinuityPolicy:
    """Validate exact protected envelope; never update settings or authorize."""
    try:
        now = _utc(now)
        if type(raw) is not bytes or not 1 <= len(raw) <= 8192 or not _digest(digest) or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
            _fail()
        outer = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(outer, dict) or set(outer) != _POLICY_FIELDS or outer["version"] != "publication-preparation-continuity-v1":
            _fail()
        publication, c = outer["publication"], outer["continuity"]
        if (not isinstance(publication, dict) or publication.get("version") not in {"publication-preparation-recurring-v1", "publication-preparation-recurring-v2"}
                or not isinstance(c, dict) or set(c) != _CONTINUITY_FIELDS or c["version"] != "shared-index-continuity-v1"
                or c["mode"] != "hold" or c["namespace"] != SHARED_INDEX_QUOTA_SOURCE or not _uuid(c["epoch"])
                or c["all_source_modes_held"] is not True or not isinstance(c["pause_before"], list)
                or len(c["pause_before"]) != len(_PAUSE_BEFORE) or set(c["pause_before"]) != _PAUSE_BEFORE):
            _fail()
        begin, end = _timestamp(c["valid_from"]), _timestamp(c["valid_until"])
        pub_begin, pub_end = _timestamp(publication.get("valid_from")), _timestamp(publication.get("valid_until"))
        account_at = _timestamp(c["account_evidence_at"])
        if not pub_begin <= begin <= now < end <= pub_end or end - begin > timedelta(days=31) or account_at > now:
            _fail()
        db = c["database"]
        if (not isinstance(db, dict) or set(db) != _DATABASE_FIELDS
                or not isinstance(db["project_id"], str) or not re.fullmatch(r"[a-z0-9-]{1,128}", db["project_id"])
                or not isinstance(db["branch_id"], str) or not re.fullmatch(r"br-[a-z0-9-]{1,125}", db["branch_id"])
                or db["project_id"].startswith("br-")):
            _fail()
        created = _timestamp(db["root_created_at"])
        reset = None if db["last_reset_at"] is None else _timestamp(db["last_reset_at"])
        if created > now or reset is not None and not created <= reset <= now:
            _fail()
        baseline = c["baseline"]
        if not isinstance(baseline, dict) or set(baseline) != _BASELINE_FIELDS:
            _fail()
        if baseline["status"] == "pending":
            if baseline["sha256"] is not None or baseline["reconciled_at"] is not None:
                _fail()
            reconciled = None
        elif baseline["status"] == "reconciled":
            reconciled = _timestamp(baseline["reconciled_at"])
            if (not _digest(baseline["sha256"]) or not begin <= reconciled <= now
                    or account_at > reconciled or created > reconciled or reset is not None and reset > reconciled):
                _fail()
        else:
            _fail()
        return ContinuityPolicy(
            digest, json.dumps(publication, sort_keys=True, separators=(",", ":")).encode(), c["namespace"], c["epoch"],
            begin, end, db["project_id"], db["branch_id"], created, reset, account_at, baseline["sha256"], reconciled,
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError("shared quota continuity policy unavailable") from None


def continuity_evidence_matches(policy: ContinuityPolicy, evidence: IndependentContinuityEvidence | None, *, now: datetime) -> bool:
    """Test-only match against independently verified current observations.

    Matching this contract is not permission to activate. A stale baseline,
    changed identity/epoch or any unknown assertion holds before metadata/GET.
    """
    try:
        if type(policy) is not ContinuityPolicy or type(evidence) is not IndependentContinuityEvidence or policy.pending:
            return False
        current = _utc(now)
        observed = _utc(evidence.observed_at)
        if not policy.valid_from <= observed <= current < policy.valid_until or current - observed > timedelta(minutes=30):
            return False
        if (not _digest(evidence.policy_digest) or not hmac.compare_digest(policy.digest, evidence.policy_digest)
                or evidence.namespace != policy.namespace or evidence.epoch != policy.epoch
                or evidence.project_id != policy.project_id or evidence.branch_id != policy.branch_id
                or _utc(evidence.root_created_at) != policy.root_created_at
                or (None if evidence.last_reset_at is None else _utc(evidence.last_reset_at)) != policy.last_reset_at
                or _utc(evidence.account_evidence_at) != policy.account_evidence_at
                or not _digest(evidence.baseline_sha256) or not hmac.compare_digest(policy.baseline_sha256, evidence.baseline_sha256)
                or _utc(evidence.baseline_reconciled_at) != policy.baseline_reconciled_at
                or not policy.valid_from <= policy.account_evidence_at <= policy.baseline_reconciled_at <= observed
                or policy.baseline_reconciled_at.date() != current.date() or policy.account_evidence_at.date() != current.date()):
            return False
        day, sep, identity = evidence.original_slot_scope.partition(":") if isinstance(evidence.original_slot_scope, str) else (None, None, None)
        if not sep or day != current.date().isoformat() or not _uuid(identity):
            return False
        return all(getattr(evidence, field_name) is True for field_name in (
            "existing_account_owner_verified", "existing_key_unchanged_verified", "free_paid_off_verified", "all_other_consumers_reconciled",
            "connection_unchanged_verified", "restore_and_import_unchanged_verified", "prior_and_pending_charges_reconciled",
            "other_source_charges_reconciled", "all_source_modes_externally_paused", "reserve_at_least_one_gb_verified",
        ))
    except (ValueError, TypeError, OverflowError):
        return False
