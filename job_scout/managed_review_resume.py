"""Counted activation of one exact paused registered test profile.

A distinct protected host must authenticate and consume the reviewed resume
admission before entering the existing counted native session. This primitive
cannot create a client, change mode/quota, source, publish, or access Sheets.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    DELIVERY_FIELDS_V2,
    ClientSheetDestinationStore,
    destination_config_sha,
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
from job_scout.operator_provisioning import _client_id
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
class ActivateVerifiedAutomaticApproval(ResumeReviewApproval):
    """Distinct automatic-mode intent bound to the current paused controls."""

    action: Literal["activate_verified_automatic_one"]


@dataclass(frozen=True, repr=False)
class RegisteredReviewResumeApproval:
    """Owner-pinned original paused registration, not a guessed control hash."""

    action: Literal["resume_registered_review_one"]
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
    registration_request_id: str
    registration_request_sha256: str
    registration_result_sha256: str
    client_name: str
    destination_name: str
    tab_name: str
    header_sha256: str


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
    registered = type(approval) is RegisteredReviewResumeApproval
    automatic = type(approval) is ActivateVerifiedAutomaticApproval
    if not registered and not automatic and type(approval) is not ResumeReviewApproval:
        return False
    action = ("resume_registered_review_one" if registered else
              "activate_verified_automatic_one" if automatic else "resume_review_one")
    return (
        approval.action == action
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
            )
        )
        and (
            _valid_registration_anchor(approval)
            if registered
            else _hex(approval.paused_control_sha256, 64)
        )
    )


def _valid_registration_anchor(approval):
    return (
        _uuid4(approval.registration_request_id)
        and approval.registration_request_id not in {approval.grant_id, approval.reservation_id}
        and all(
            _hex(value, 64)
            for value in (
                approval.registration_request_sha256,
                approval.registration_result_sha256,
                approval.header_sha256,
            )
        )
        and all(
            type(value) is str and value and value == value.strip()
            for value in (
                approval.client_name,
                approval.destination_name,
                approval.tab_name,
            )
        )
        and approval.client_id == _client_id(approval.client_name, approval.registration_request_id)
        and approval.destination_id == "jobs"
        and approval.destination_name == f"{approval.client_name} Jobs"
        and approval.sourcing_plan_id == f"operator-{approval.client_id}"
        and approval.managed_revision == 1
    )


def _registered_prior(c, approval, paused, dest, managed, now):
    """Reconstruct the exact originally registered paused controls under the writer lock."""
    row = c.execute(
        "SELECT operation,state,request_sha256,payload_json,result_json,error_code,error_message,"
        "created_at,updated_at FROM operator_provisioning_requests WHERE request_id=?",
        (approval.registration_request_id,),
    ).fetchone()
    expected_result = {
        "client_name": approval.client_name,
        "destination_name": approval.destination_name,
        "profile_id": approval.profile_id,
        "delivery_mode": "review",
        "daily_limit": 1,
        "sheet_status": "ready",
        "brief_revision": 1,
        "profile_status": "paused",
    }
    raw_expected = json.dumps(
        expected_result, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if (
        row is None
        or row["operation"] != "create_client"
        or row["state"] != "completed"
        or row["request_sha256"] != approval.registration_request_sha256
        or row["payload_json"] != "{}"
        or row["result_json"] != raw_expected
        or _digest(expected_result) != approval.registration_result_sha256
        or row["error_code"] is not None
        or row["error_message"] is not None
        or row["created_at"] != row["updated_at"]
    ):
        _hold()
    registered_at = datetime.fromisoformat(row["created_at"])
    if (
        not _utc(registered_at)
        or registered_at.isoformat() != row["created_at"]
        or registered_at > now
        or managed.created_at != registered_at
        or managed.updated_at != registered_at
        or managed.display_name != approval.client_name
        or managed.destination_name != approval.destination_name
        or dest.display_name != approval.destination_name
        or dest.tab_name != approval.tab_name
        or dest.header_sha256 != approval.header_sha256
        or dest.header not in (DELIVERY_FIELDS, DELIVERY_FIELDS_V2)
        or dest.column_mapping != {field: field for field in dest.header}
        or not dest.created_at <= dest.updated_at <= registered_at
    ):
        _hold()
    expected_destination = destination_config_sha(
        client_id=approval.client_id,
        destination_id=approval.destination_id,
        spreadsheet_id=approval.spreadsheet_id,
        sheet_id=approval.sheet_id,
        tab_name=approval.tab_name,
        header=dest.header,
        column_mapping={field: field for field in dest.header},
    )
    expected = ClientDeliveryProfile(
        client_id=approval.client_id,
        destination_id=approval.destination_id,
        sourcing_plan_id=approval.sourcing_plan_id,
        daily_quota=1,
        status="paused",
        delivery_mode="review",
        timezone="Africa/Lagos",
        created_at=registered_at,
        updated_at=registered_at,
    )
    if expected != paused or expected_destination != approval.destination_sha256:
        _hold()
    return recurring_profile_control_sha256(expected, expected_destination)


def _read_exact(c, approval, *, expected_mode="review"):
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
        or profile.delivery_mode != expected_mode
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
    """Existing strict digest action: do not infer a historic registration."""
    if type(approval) is not ResumeReviewApproval:
        _hold()
    return _resume(repository=repository, approval=approval, authorize=authorize)


def resume_registered_review_one(*, repository, approval, authorize):
    """Distinct original-registration action, same counted writer and checks."""
    if type(approval) is not RegisteredReviewResumeApproval:
        _hold()
    return _resume(repository=repository, approval=approval, authorize=authorize)


def activate_verified_automatic_one(*, repository, approval, authorize):
    """Atomic active/automatic control change on the existing counted writer."""
    if type(approval) is not ActivateVerifiedAutomaticApproval:
        _hold()
    return _resume(repository=repository, approval=approval, authorize=authorize)


def _resume(*, repository, approval, authorize):
    try:
        now = datetime.now(UTC)
        if not _valid(approval, now) or not callable(authorize):
            _hold()
        session = _adapter.get()
        deadline = approval.expires_at
        target_mode = "auto" if type(approval) is ActivateVerifiedAutomaticApproval else "review"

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
            prior = (
                _registered_prior(c, approval, paused, dest, managed, now)
                if type(approval) is RegisteredReviewResumeApproval
                else approval.paused_control_sha256
            )
            if (
                paused.status != "paused"
                or recurring_profile_control_sha256(paused, dest.config_sha256) != prior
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
                {**paused.model_dump(), "status": "active", "delivery_mode": target_mode, "updated_at": now}
            )
            permission()
            ClientDeliveryProfileStore.write_prepared(c, active)
            if _read_exact(c, approval, expected_mode=target_mode) != (active, dest, managed):
                _hold()
            permission()
        current()
        with repository.connect() as c:
            c.execute("SET TRANSACTION READ ONLY")
            if _read_exact(c, approval, expected_mode=target_mode) != (active, dest, managed):
                _hold()
        current()
        return ResumeReviewReceipt(
            _digest(asdict(approval)),
            approval.grant_id,
            prior,
            recurring_profile_control_sha256(active, dest.config_sha256),
            datetime.now(UTC),
        )
    except Exception:  # noqa: BLE001 -- no client, DB, or private receipt details.
        _hold()
