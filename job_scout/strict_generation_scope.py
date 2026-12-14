"""Read-only scope attribution shared by explicitly bound delivery checks."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import UUID

from job_scout.delivery_destinations import logical_destination
from job_scout.domain.models import RemoteStatus, RuleIntent, SearchBrief, UnknownEligibilityPolicy
from job_scout.operator_clients import brief_sha256
from job_scout.sourcing_plan import SourcingPlan

_HEX = re.compile(r"[0-9a-f]{64}")
_FIELDS = (
    "client_id", "destination", "destination_id", "destination_config_sha256",
    "brief_revision_id", "brief_sha256", "match_scope_id",
)
_UNRESOLVED = """
    WHERE client_id=? AND destination=? AND status!='delivered'
    AND (status='prepared' OR export_before_sha256 IS NOT NULL
         OR export_after_sha256 IS NOT NULL
         OR (status='failed' AND delivered_at IS NULL
             AND error LIKE 'prepared posting is no longer fresh at delivery:%'))
    ORDER BY assembled_at,batch_id LIMIT 2
"""


@dataclass(frozen=True)
class Binding:
    """Externally attested fixture identity and expected current authority."""

    client_id: str
    destination_id: str
    plan_id: str
    authority: Literal["managed", "file"]
    revision: str
    digest: str


@dataclass(frozen=True)
class FileSnapshot:
    """Already supplied fixture bytes; neither path is opened by this probe."""

    plan_json: bytes
    brief_path_as_declared: str
    brief_json: bytes


@dataclass(frozen=True)
class Proof:
    outcome: Literal["disabled", "hold", "none", "exact_comparable"]
    reason: str
    authority: Literal["unknown", "managed", "file"] = "unknown"


def _canonical_generation(value: str) -> bool:
    try:
        generation = UUID(value)
        return generation.version == 4 and str(generation) == value
    except (TypeError, ValueError, AttributeError):
        return False


def _validate_policy(brief: SearchBrief, client_id: str) -> bool:
    return (
        brief.client_id == client_id
        and brief.target_market.intent is RuleIntent.MUST
        and brief.target_market.countries == {"United States"}
        and brief.target_market.unknown_policy is UnknownEligibilityPolicy.REJECT
        and brief.work_mode.intent is RuleIntent.MUST
        and brief.work_mode.modes == {RemoteStatus.REMOTE}
        and brief.work_mode.unknown_policy is UnknownEligibilityPolicy.REJECT
        and brief.work_mode.reject_recurring_in_person_attendance is True
    )


def _prove(
    c, binding: Binding, files: FileSnapshot | None, *, postgres: bool,
    expected_batch_id: str | None = None,
    expected_generation_id: str | None = None,
    expect_no_pending: bool = False,
    expected_registration_digest: str | None = None,
) -> Proof:
    if (
        binding.authority not in {"managed", "file"}
        or not isinstance(binding.digest, str)
        or not _HEX.fullmatch(binding.digest)
        or any(
            not isinstance(value, str) or not value or value.strip() != value
            for value in (binding.client_id, binding.destination_id, binding.plan_id, binding.revision)
        )
    ):
        return Proof("hold", "unattested_binding")
    destination = logical_destination(binding.destination_id)
    rows = c.execute(
        "SELECT p.sourcing_plan_id, p.status, d.status AS destination_status, d.config_sha256 "
        "FROM client_delivery_profiles p JOIN client_sheet_destinations d "
        "ON p.client_id=d.client_id AND p.destination_id=d.destination_id "
        "WHERE p.client_id=? AND p.destination_id=? LIMIT 2",
        (binding.client_id, binding.destination_id),
    ).fetchall()
    if (
        len(rows) != 1
        or rows[0]["sourcing_plan_id"] != binding.plan_id
        or rows[0]["status"] != "active"
        or rows[0]["destination_status"] != "ready"
        or not _HEX.fullmatch(rows[0]["config_sha256"] or "")
    ):
        return Proof("hold", "profile_or_destination_unproved")
    registration_digest = rows[0]["config_sha256"]
    if expected_registration_digest is not None and registration_digest != expected_registration_digest:
        return Proof("hold", "destination_registration_changed")

    managed = c.execute(
        "SELECT client_id, destination_id, sourcing_plan_id, brief_revision, "
        "brief_sha256, search_brief_json FROM operator_clients "
        "WHERE client_id=? OR sourcing_plan_id=? LIMIT 2",
        (binding.client_id, binding.plan_id),
    ).fetchall()
    if binding.authority == "managed":
        if len(managed) != 1 or files is not None:
            return Proof("hold", "managed_authority_unproved")
        row = managed[0]
        if (
            row["client_id"] != binding.client_id
            or row["destination_id"] != binding.destination_id
            or row["sourcing_plan_id"] != binding.plan_id
            or type(row["brief_revision"]) is not int
            or row["brief_revision"] < 1
            or binding.revision != f'operator-r{row["brief_revision"]}'
            or binding.digest != row["brief_sha256"]
        ):
            return Proof("hold", "managed_authority_unproved")
        brief = SearchBrief.model_validate_json(row["search_brief_json"])
        if brief_sha256(brief) != binding.digest:
            return Proof("hold", "managed_digest_mismatch")
    else:
        if managed or files is None:
            return Proof("hold", "file_authority_unproved")
        plan = SourcingPlan.model_validate_json(files.plan_json)
        if (
            plan.plan_id != binding.plan_id
            or plan.search_brief != files.brief_path_as_declared
            or PurePosixPath(files.brief_path_as_declared).stem != binding.revision
            or sha256(files.brief_json).hexdigest() != binding.digest
        ):
            return Proof("hold", "file_authority_unproved")
        brief = SearchBrief.model_validate_json(files.brief_json)
    if not _validate_policy(brief, binding.client_id):
        return Proof("hold", "strict_policy_unproved", binding.authority)

    # Read only the narrow request attributes; do not load/export frozen rows,
    # job payloads, candidate IDs, or either journal digest.
    projection = ", ".join(
        (f"(request_json::jsonb ->> '{key}') AS {key}" if postgres
         else f"json_extract(request_json, '$.{key}') AS {key}")
        for key in _FIELDS
    )
    pending = c.execute(
        f"SELECT batch_id, generation_id, {projection} FROM daily_batches {_UNRESOLVED}",
        (binding.client_id, destination),
    ).fetchall()
    if not pending:
        if expected_generation_id is not None:
            return Proof("hold", "requested_generation_not_pending", binding.authority)
        return Proof("none", "no_pending_generation", binding.authority)
    if expect_no_pending:
        return Proof("hold", "new_pending_generation", binding.authority)
    if len(pending) != 1:
        return Proof("hold", "ambiguous_pending_generation", binding.authority)
    row = pending[0]
    if (
        (expected_batch_id is not None and row["batch_id"] != expected_batch_id)
        or (expected_generation_id is not None and row["generation_id"] != expected_generation_id)
    ):
        return Proof("hold", "requested_generation_not_pending", binding.authority)
    if not _canonical_generation(row["generation_id"]):
        return Proof("hold", "generation_unproved", binding.authority)
    expected = (
        binding.client_id, destination, binding.destination_id, registration_digest,
        binding.revision, binding.digest, binding.digest,
    )
    if any(not isinstance(row[key], str) or not row[key] for key in _FIELDS):
        return Proof("hold", "frozen_scope_missing", binding.authority)
    if tuple(row[key] for key in _FIELDS) != expected:
        return Proof("hold", "frozen_scope_mismatch", binding.authority)
    return Proof("exact_comparable", "scope_matches_not_release_permission", binding.authority)


def inspect_sqlite(
    path: Path, binding: Binding, *, files: FileSnapshot | None = None, enabled: bool = False
) -> Proof:
    if enabled is not True:
        return Proof("disabled", "explicit_fixture_opt_in_required")
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as c:
            c.row_factory = sqlite3.Row
            c.execute("BEGIN")
            try:
                return _prove(c, binding, files, postgres=False)
            finally:
                c.rollback()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return Proof("hold", "read_or_validation_failed")


def inspect_postgres(
    raw, binding: Binding, *, files: FileSnapshot | None = None, enabled: bool = False
) -> Proof:
    """Probe an already-open idle disposable psycopg handle, never a DSN."""
    if enabled is not True:
        return Proof("disabled", "explicit_fixture_opt_in_required")
    from psycopg import Error
    from psycopg.pq import TransactionStatus
    from psycopg.rows import dict_row

    from job_scout.storage.postgres import PostgresConnection

    if (
        raw.autocommit or raw.info.transaction_status != TransactionStatus.IDLE
        or raw.row_factory is not dict_row
    ):
        # Never roll back a caller's active transaction.
        return Proof("hold", "idle_fixture_connection_required")
    try:
        raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        raw.execute("SET LOCAL statement_timeout = '5s'")
        return _prove(PostgresConnection(raw), binding, files, postgres=True)
    except (Error, sqlite3.Error, OSError, ValueError, TypeError):
        return Proof("hold", "read_or_validation_failed")
    finally:
        raw.rollback()
