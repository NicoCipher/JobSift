"""Default-off, exact-profile gate for stale strict-remote delivery."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from job_scout.delivery_destinations import logical_destination
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.sourcing_plan import SourcingPlan
from job_scout.storage.factory import create_repository, postgres_database_url
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres
from job_scout.strict_generation_scope import (
    _HEX,
    _UNRESOLVED,
    Binding,
    FileSnapshot,
    _canonical_generation,
    _prove,
)

_ENV = "JOBSIFT_STRICT_DELIVERY_BINDING"
_HOLD = "strict_pending_scope_hold"
_RECONCILED = "strict_prior_append_reconciled"


def active_binding() -> Binding | None:
    raw = os.environ.get(_ENV)
    if raw is None:
        return None
    try:
        value = Binding(**json.loads(raw))
        if (
            value.authority not in {"managed", "file"}
            or not _HEX.fullmatch(value.digest)
            or any(not isinstance(v, str) or not v or v != v.strip()
                   for v in (value.client_id, value.destination_id, value.plan_id, value.revision))
        ):
            raise ValueError("invalid strict binding")
        logical_destination(value.destination_id)
        return value
    except (TypeError, ValueError):
        raise ValueError("strict delivery binding is invalid") from None


def matches(binding: Binding, client_id: str, destination_id: str | None) -> bool:
    return (binding.client_id, binding.destination_id) == (client_id, destination_id)


def canonical_control_id(value: str | None) -> str | None:
    # Match ClientDeliveryProfileStore.get_by_control_id before any writes.
    return value.strip().casefold() if value is not None else None


def control_id(binding: Binding) -> str:
    return delivery_profile_control_id(binding.client_id, binding.destination_id)


def binding_files(binding: Binding, plan_path: Path | None = None) -> FileSnapshot | None:
    if binding.authority != "file":
        return None
    if plan_path is None:
        root = Path(os.getenv("JOBSIFT_PLAN_DIR", "config/sourcing_plans"))
        possible = []
        for path in sorted(root.glob("*.json")):
            raw = path.read_bytes()
            plan = SourcingPlan.model_validate_json(raw)
            if plan.plan_id == binding.plan_id:
                possible.append((path, raw, plan))
        if len(possible) != 1:
            raise ValueError("expected exactly one bound sourcing plan")
        plan_path, raw, plan = possible[0]
    else:
        raw = plan_path.read_bytes()
        plan = SourcingPlan.model_validate_json(raw)
    brief_path = Path(plan.search_brief)
    if not brief_path.is_absolute():
        brief_path = plan_path.parent / brief_path
    return FileSnapshot(raw, plan.search_brief, brief_path.read_bytes())


@contextmanager
def reading(database: Path):
    url = postgres_database_url()
    if url is None:
        if os.getenv("TURSO_DATABASE_URL"):
            raise ValueError("strict delivery does not support Turso snapshots")
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as raw:
            raw.row_factory = sqlite3.Row
            raw.execute("BEGIN")
            try:
                yield raw
            finally:
                raw.rollback()
        return

    import psycopg
    from psycopg.rows import dict_row

    from job_scout.storage.postgres import PostgresConnection

    try:
        with closing(connect_postgres("strict_review", url, row_factory=dict_row, connect_timeout=5)) as raw:
            try:
                raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                raw.execute("SET LOCAL statement_timeout = '5s'")
                yield PostgresConnection(raw)
            finally:
                raw.rollback()
    except (psycopg.Error, NeonTransferAdmissionHeld):
        raise sqlite3.DatabaseError("strict scope could not read the destination state") from None


def _confirmed_candidate(c, binding: Binding, reviewed_generation: str | None):
    rows = c.execute(
        "SELECT batch_id, generation_id, export_before_sha256, export_after_sha256 "
        f"FROM daily_batches {_UNRESOLVED}",
        (binding.client_id, logical_destination(binding.destination_id)),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    before, after = row["export_before_sha256"], row["export_after_sha256"]
    if (
        not _canonical_generation(row["generation_id"])
        or (reviewed_generation is not None and row["generation_id"] != reviewed_generation)
        or not all(isinstance(x, str) and _HEX.fullmatch(x) for x in (before, after))
        or before == after
    ):
        return None
    return row


def guard_before_mutation(
    database: Path, binding: Binding, *, plan_path: Path | None = None,
    requested_batch_id: str | None = None, reviewed_generation: str | None = None,
    reconciliation_allowed: bool = True, bound_repository=None,
) -> dict[str, object] | None:
    """Return a terminal outcome for this bound target; None allows normal processing."""
    from job_scout.orchestration.daily_batch import finalize_daily_batch

    @contextmanager
    def bound_read():
        # The explicitly initialized counted repository remains the sole
        # database connection owner. No environment DSN copy or fallback.
        from job_scout.storage.postgres import PostgresRepository

        if type(bound_repository) is not PostgresRepository or bound_repository.initialized_only is not True:
            raise ValueError("bound preparation repository held")
        with bound_repository.connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            yield connection

    pending = None
    try:
        files = binding_files(binding, plan_path)
        with (bound_read() if bound_repository is not None else reading(database)) as c:
            proof = _prove(
                c, binding, files, postgres=getattr(c, "is_postgres", False),
                expected_batch_id=requested_batch_id,
            )
            if proof.outcome == "exact_comparable":
                if reviewed_generation is not None:
                    generation = c.execute(
                        "SELECT generation_id FROM daily_batches WHERE batch_id=?",
                        (requested_batch_id,),
                    ).fetchone()
                    if generation is None or generation["generation_id"] != reviewed_generation:
                        return {"action": _HOLD}
                return None
            if proof.outcome == "none":
                if requested_batch_id is None:
                    return None
                committed = c.execute(
                    "SELECT generation_id FROM daily_batches WHERE batch_id=? AND client_id=? "
                    "AND destination=? AND status='delivered'",
                    (requested_batch_id, binding.client_id, logical_destination(binding.destination_id)),
                ).fetchone()
                if committed is not None and (
                    reviewed_generation is None or committed["generation_id"] == reviewed_generation
                ):
                    return {"action": "strict_already_delivered", "batch_status": "delivered"}
            if reconciliation_allowed and proof.reason in {"frozen_scope_missing", "frozen_scope_mismatch"}:
                pending = _confirmed_candidate(c, binding, reviewed_generation)
        if pending is not None:
            result = finalize_daily_batch(
                repository=bound_repository if bound_repository is not None else create_repository(database, initialized_only=True),
                batch_id=pending["batch_id"],
                expected_generation_id=pending["generation_id"],
                reconcile_only=True,
                confirmed_existing_only=True,
            )
            if result.status == "delivered":
                return {"action": _RECONCILED, "batch_status": "delivered"}
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return {"action": _HOLD}
    return {"action": _HOLD}


def _target_matches(c, binding: Binding, client_id: str, destination: str) -> bool:
    if client_id != binding.client_id:
        return False
    if destination == logical_destination(binding.destination_id):
        return True
    if not destination.startswith("gsheet:"):
        return False
    from job_scout.export.batch_sheets import sheet_destination

    row = c.execute(
        "SELECT spreadsheet_id,tab_name FROM client_sheet_destinations "
        "WHERE client_id=? AND destination_id=?",
        (binding.client_id, binding.destination_id),
    ).fetchone()
    # Without registration we cannot distinguish this legacy Sheet from the bound one.
    return row is None or destination == sheet_destination(row["spreadsheet_id"], row["tab_name"])


def requested_bound(database: Path, binding: Binding, batch_id: str) -> bool:
    """Classify only the requested release identity before any store creation."""
    with reading(database) as c:
        row = c.execute(
            "SELECT client_id,destination FROM daily_batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return row is not None and _target_matches(c, binding, row["client_id"], row["destination"])


@dataclass(frozen=True, repr=False)
class StaticAutoReleaseControl:
    """Exact existing static client commitment, not an admission issuer.

    Only a separately authenticated, counted one-use host may construct this
    after authenticating owner permission, the registered destination and the
    selected generation. The ordinary CLI/scheduler never constructs it.
    """

    batch_id: str
    generation_id: str
    evaluation_id: str
    profile_control_sha256: str
    destination_config_sha256: str
    issued_at: datetime
    expires_at: datetime


def static_automatic_target_matches(binding, destination=None):
    """Reuse the existing original profile/physical tab constraint."""
    from job_scout.manual_yield import _US_TAB

    if (type(binding) is not Binding or binding.authority != "file"
            or (binding.client_id, binding.destination_id) != ("nicocipher", "primary-jobs")):
        return False
    return destination is None or (
        (destination.client_id, destination.destination_id) == (binding.client_id, binding.destination_id)
        and sha256(f"{destination.spreadsheet_id}:{destination.sheet_id}".encode()).hexdigest() == _US_TAB
    )


def check_static_auto_control(c, result, control, *, now):
    """Refuse a new append if the original Cypher profile/authority changed.

    Invoked inside the existing writer transaction, never from a Sheet-only
    caller. Does not supply owner authority or reserve resource usage.
    """
    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.delivery_profiles import ClientDeliveryProfileStore
    from job_scout.headcount_precharged_verification import recurring_profile_control_sha256

    request = result.request
    binding = active_binding()
    if (type(control) is not StaticAutoReleaseControl or type(now) is not datetime or now.tzinfo is not UTC
            or type(control.issued_at) is not datetime or control.issued_at.tzinfo is not UTC
            or type(control.expires_at) is not datetime or control.expires_at.tzinfo is not UTC
            or not control.issued_at <= now < control.expires_at <= control.issued_at + timedelta(minutes=10)
            or (control.batch_id, control.generation_id, control.evaluation_id) !=
               (result.batch_id, result.generation_id, request.evaluation_id)
            or not isinstance(control.profile_control_sha256, str) or not _HEX.fullmatch(control.profile_control_sha256)
            or not isinstance(control.destination_config_sha256, str) or not _HEX.fullmatch(control.destination_config_sha256)
            or (request.client_id,request.destination_id,request.destination) !=
               ("nicocipher","primary-jobs",logical_destination("primary-jobs"))
            or request.destination_config_sha256 != control.destination_config_sha256
            or request.requested_quota != 1 or result.selected_count != 1 or request.include_needs_review
            or not request.uses_bound_publication_proof or request.managed_proof_delivery_mode is not None
            or request.static_auto_prepared != "static-auto-v1"
            or not static_automatic_target_matches(binding) or not matches(binding,request.client_id,request.destination_id)):
        raise RetryableDestinationConflict("static automatic control held")
    profile_row=ClientDeliveryProfileStore._select(c,request.client_id,request.destination_id)
    destination_row=c.execute("SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?",
                              (request.client_id, request.destination_id)).fetchone()
    if profile_row is None or destination_row is None:
        raise RetryableDestinationConflict("static automatic control held")
    profile=ClientDeliveryProfileStore._from_row(profile_row)
    destination=ClientSheetDestinationStore._from_row(destination_row)
    if (profile.status!="active" or profile.delivery_mode!="auto" or profile.sourcing_plan_id!=binding.plan_id
            or destination.status!="ready" or destination.purpose!="verified"
            or destination.config_sha256!=control.destination_config_sha256
            or not static_automatic_target_matches(binding, destination)
            or not destination.column_mapping.get("Job Description")
            or recurring_profile_control_sha256(profile,destination.config_sha256)!=control.profile_control_sha256
            or ClientDeliveryProfileStore.delivered_today_under_lock(c,profile,destination,now=now)>=profile.daily_quota):
        raise RetryableDestinationConflict("static automatic control held")


def _scope_errors(c) -> tuple[type[Exception], ...]:
    errors = (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error)
    if getattr(c, "is_postgres", False):
        from psycopg import Error

        errors += (Error,)
    return errors


def check_locked_scope(
    c, request, batch_id: str, *, generation_id: str | None,
    pinned_binding: Binding | None = None,
) -> Binding | None:
    """Revalidate current authority and the exact frozen generation under lock."""
    try:
        binding = active_binding()
        if pinned_binding is not None and binding != pinned_binding:
            raise RetryableDestinationConflict(_HOLD)
        if binding is None:
            return None
        if not (
            matches(binding, request.client_id, request.destination_id)
            or _target_matches(c, binding, request.client_id, request.destination)
        ):
            return None
        proof = _prove(
            c, binding, binding_files(binding), postgres=getattr(c, "is_postgres", False),
            expected_batch_id=batch_id, expected_generation_id=generation_id,
        )
    except _scope_errors(c):
        # Driver failures in the authorization read must not mark the batch failed.
        raise RetryableDestinationConflict(_HOLD) from None
    if not generation_id or proof.outcome != "exact_comparable":
        raise RetryableDestinationConflict(_HOLD)
    return binding


def link_observation_check(
    c, binding: Binding, *, expected_batch_id: str | None,
    expected_generation_id: str | None,
    registration_digest: str,
) -> None:
    """Fail before any imported-link rows if authority or pending scope changed."""
    try:
        if active_binding() != binding:
            raise RetryableDestinationConflict(_HOLD)
        proof = _prove(
            c, binding, binding_files(binding), postgres=getattr(c, "is_postgres", False),
            expected_batch_id=expected_batch_id,
            expected_generation_id=expected_generation_id,
            expect_no_pending=expected_batch_id is None,
            expected_registration_digest=registration_digest,
        )
    except _scope_errors(c):
        raise RetryableDestinationConflict(_HOLD) from None
    expected = "none" if expected_batch_id is None else "exact_comparable"
    if proof.outcome != expected:
        raise RetryableDestinationConflict(_HOLD)


def link_observation_guard(
    repository, binding: Binding, *, expected_batch_id: str | None = None,
    expected_generation_id: str | None = None, defer_if_pending: bool = False,
) -> tuple[Callable[[object], None], str] | None:
    """Pin the observation decision before Sheet I/O; return a write-lock proof."""
    if (expected_batch_id is None) != (expected_generation_id is None):
        raise RetryableDestinationConflict(_HOLD)
    with repository.connect() as c:
        registration = c.execute(
            "SELECT config_sha256 FROM client_sheet_destinations "
            "WHERE client_id=? AND destination_id=?",
            (binding.client_id, binding.destination_id),
        ).fetchone()
        if registration is None or not _HEX.fullmatch(registration["config_sha256"] or ""):
            raise RetryableDestinationConflict(_HOLD)
        registration_digest = registration["config_sha256"]
        if defer_if_pending and expected_batch_id is None:
            row = c.execute(
                f"SELECT batch_id FROM daily_batches {_UNRESOLVED}",
                (binding.client_id, logical_destination(binding.destination_id)),
            ).fetchone()
            if row is not None:
                # Recovery/review has its own generation-aware path; no
                # proactive Sheet observation of this pending destination.
                return None
        link_observation_check(
            c, binding,
            expected_batch_id=expected_batch_id, expected_generation_id=expected_generation_id,
            registration_digest=registration_digest,
        )

    def verify(c):
        link_observation_check(
            c, binding,
            expected_batch_id=expected_batch_id, expected_generation_id=expected_generation_id,
            registration_digest=registration_digest,
        )

    return verify, registration_digest


def check_locked_preparation(c, request) -> None:
    """A bound generation may be inserted only with exact authority and no pending batch."""
    try:
        binding = active_binding()
        if binding is None:
            return
        if not (
            matches(binding, request.client_id, request.destination_id)
            or _target_matches(c, binding, request.client_id, request.destination)
        ):
            return
        if (
            not matches(binding, request.client_id, request.destination_id)
            or request.destination != logical_destination(binding.destination_id)
            or request.brief_revision_id != binding.revision
            or request.brief_sha256 != binding.digest
            or request.match_scope_id != binding.digest
            or not _HEX.fullmatch(request.destination_config_sha256 or "")
        ):
            raise RetryableDestinationConflict(_HOLD)
        proof = _prove(
            c, binding, binding_files(binding), postgres=getattr(c, "is_postgres", False),
            expect_no_pending=True, expected_registration_digest=request.destination_config_sha256,
        )
    except _scope_errors(c):
        raise RetryableDestinationConflict(_HOLD) from None
    if proof.outcome != "none":
        raise RetryableDestinationConflict(_HOLD)
