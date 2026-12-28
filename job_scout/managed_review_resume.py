"""Counted activation of one exact paused registered test profile.

A distinct protected host must authenticate and consume the reviewed resume
admission before entering the existing counted native session. This primitive
cannot create a client, change mode/quota, source, publish, or access Sheets.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from job_scout.delivery_destinations import (
    ClientSheetDestinationStore,
    paired_legacy_destination,
    require_no_unresolved_legacy_append,
)
from job_scout.delivery_profiles import (
    ClientDeliveryProfile,
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.headcount_precharged_verification import (
    _require_clear_destination,
    recurring_profile_control_sha256,
)
from job_scout.managed_recurring_verification import _counted
from job_scout.mandatory_only_match import blank_optional_preferences
from job_scout.neon_provider_backed_pilot import _digest, _utc
from job_scout.neon_transfer_budget import _hex
from job_scout.operator_clients import OperatorClientStore, provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.postgres_connect import _adapter
from job_scout.teamtailor_discovery_preparation import _RegistrationReads


@dataclass(frozen=True, repr=False)
class ResumeReviewApproval:
    action: Literal["resume_review_one"]
    stage_run_id: str
    stage_head_sha: str
    attempt: int
    grant_id: str
    reservation_id: str
    expires_at: datetime
    client_id: str
    profile_id: str
    destination_id: str
    destination_sha256: str
    spreadsheet_id: str
    sheet_id: int
    sourcing_plan_id: str
    managed_revision: int
    managed_brief_sha256: str
    stable_brief_sha256: str
    paused_control_sha256: str


@dataclass(frozen=True, repr=False)
class ResumeReviewReceipt:
    approval_sha256: str
    grant_id: str
    prior_control_sha256: str
    active_control_sha256: str
    committed_at: datetime


class ManagedReviewResumeHeld(RuntimeError):
    pass


def _hold():
    raise ManagedReviewResumeHeld("managed review activation held") from None


def _uuid4(value):
    return type(value) is str and str(UUID(value, version=4)) == value


def _valid(approval, now):
    return (
        type(approval) is ResumeReviewApproval
        and approval.action == "resume_review_one"
        and type(approval.stage_run_id) is str
        and approval.stage_run_id.isascii()
        and approval.stage_run_id.isdecimal()
        and not approval.stage_run_id.startswith("0")
        and 1 <= len(approval.stage_run_id) <= 19
        and _hex(approval.stage_head_sha, 40)
        and type(approval.attempt) is int
        and approval.attempt == 1
        and _uuid4(approval.grant_id)
        and _uuid4(approval.reservation_id)
        and approval.grant_id != approval.reservation_id
        and _utc(now)
        and _utc(approval.expires_at)
        and now < approval.expires_at <= now + timedelta(minutes=10)
        and all(
            type(v) is str and v and v == v.strip()
            for v in (
                approval.client_id,
                approval.destination_id,
                approval.spreadsheet_id,
                approval.sourcing_plan_id,
            )
        )
        and approval.profile_id
        == delivery_profile_control_id(approval.client_id, approval.destination_id)
        and type(approval.sheet_id) is int
        and approval.sheet_id >= 0
        and type(approval.managed_revision) is int
        and approval.managed_revision >= 1
        and all(
            _hex(v, 64)
            for v in (
                approval.destination_sha256,
                approval.managed_brief_sha256,
                approval.stable_brief_sha256,
                approval.paused_control_sha256,
            )
        )
    )


def _read_exact(c, approval):
    coords = (approval.client_id, approval.destination_id)
    row = ClientDeliveryProfileStore._select(c, *coords)
    dest = c.execute(
        "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?", coords
    ).fetchone()
    managed = c.execute(
        "SELECT * FROM operator_clients WHERE client_id=? AND destination_id=?", coords
    ).fetchone()
    if row is None or dest is None or managed is None:
        _hold()
    profile = ClientDeliveryProfileStore._from_row(row)
    destination = ClientSheetDestinationStore._from_row(dest)
    config = OperatorClientStore._from_row(managed)
    if (
        (profile.client_id, profile.destination_id) != coords
        or profile.sourcing_plan_id != approval.sourcing_plan_id
        or profile.daily_quota != 1
        or profile.delivery_mode != "review"
        or profile.timezone != "Africa/Lagos"
        or (destination.client_id, destination.destination_id) != coords
        or destination.status != "ready"
        or destination.purpose != "verified"
        or (destination.spreadsheet_id, destination.sheet_id, destination.config_sha256)
        != (approval.spreadsheet_id, approval.sheet_id, approval.destination_sha256)
        or (config.client_id, config.destination_id) != coords
        or config.sourcing_plan_id != approval.sourcing_plan_id
        or config.brief.client_id != approval.client_id
        or config.brief_revision != approval.managed_revision
        or config.brief_sha256 != approval.managed_brief_sha256
        or provisioning_payload_sha256(config.brief.model_dump(mode="json")) != config.brief_sha256
        or _stable_brief_fingerprint(config.brief) != approval.stable_brief_sha256
        or not blank_optional_preferences(config.brief)
    ):
        _hold()
    return profile, destination, config


def resume_review_one(*, repository, approval, authorize):
    """Existing writer only, authenticated exact counted session, one row."""
    try:
        now = datetime.now(UTC)
        if not _valid(approval, now) or not callable(authorize):
            _hold()
        session = _adapter.get()
        deadline = approval.expires_at

        def permission():
            if (
                _adapter.get() is not session
                or authorize(approval, session) is not True
                or _adapter.get() is not session
                or not session._active
                or session._failed
                or not session._same_thread()
                or session._expired()
                or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
                or not now <= datetime.now(UTC) < deadline
            ):
                _hold()

        def current():
            _counted(repository, deadline)
            permission()
            _counted(repository, deadline)

        current()
        if session._max_leases - session._leases < 2:
            _hold()
        with repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            permission()
            paused, dest, managed = _read_exact(c, approval)
            if (
                paused.status != "paused"
                or recurring_profile_control_sha256(paused, dest.config_sha256)
                != approval.paused_control_sha256
                or not paused.created_at <= paused.updated_at <= now
            ):
                _hold()
            _require_clear_destination(
                _RegistrationReads(c), approval.client_id, approval.destination_id
            )
            legacy = paired_legacy_destination(approval.client_id, dest)
            if legacy is not None:
                require_no_unresolved_legacy_append(c, approval.client_id, legacy)
            active = ClientDeliveryProfile.model_validate(
                {**paused.model_dump(), "status": "active", "updated_at": now}
            )
            permission()
            ClientDeliveryProfileStore.write_prepared(c, active)
            if _read_exact(c, approval) != (active, dest, managed):
                _hold()
            permission()
        current()
        with repository.connect() as c:
            c.execute("SET TRANSACTION READ ONLY")
            if _read_exact(c, approval) != (active, dest, managed):
                _hold()
        current()
        return ResumeReviewReceipt(
            _digest(asdict(approval)),
            approval.grant_id,
            approval.paused_control_sha256,
            recurring_profile_control_sha256(active, dest.config_sha256),
            datetime.now(UTC),
        )
    except Exception:  # noqa: BLE001 -- no client, DB, or private receipt details.
        _hold()
