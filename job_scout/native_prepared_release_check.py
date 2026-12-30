"""Compare a native receipt to the current registered prepared generation.

No release is performed here. The protected owner release launcher must verify
actual encrypted stage artifact provenance and new release approval, then call
the existing counted finalizer. This helper does not admit a connection.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from job_scout.delivery_destinations import DELIVERED_ON, ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.managed_receipt_release import (
    ManagedAutomaticReleaseApproval,
    ManagedReleaseApproval,
    _approval_delivery_mode,
)
from job_scout.native_prepared_proof import NativePreparationProjection, native_prepared_proof
from job_scout.neon_provider_backed_pilot import _hold
from job_scout.operator_clients import OperatorClientStore
from job_scout.teamtailor_discovery_preparation import registration_reads


def native_approval_matches(projection, approval, now):
    """A fresh owner approval may shorten, never extend, the committed target."""
    try:
        return (
            type(projection) is NativePreparationProjection
            and type(approval) in (ManagedReleaseApproval, ManagedAutomaticReleaseApproval)
            and type(approval) is type(projection.target)
            and type(now) is datetime and now.tzinfo is UTC
            and type(approval.expires_at) is datetime and approval.expires_at.tzinfo is UTC
            and now < approval.expires_at <= projection.proof.deadline
            and replace(approval,expires_at=projection.target.expires_at)==projection.target
        )
    except (AttributeError,TypeError,ValueError):
        return False


def match_current_native_preparation(repository, batch, projection, approval, now):
    """One exact registration read; reject changed controls before Sheets."""
    try:
        if not native_approval_matches(projection,approval,now):
            _hold()
        with registration_reads(repository) as reader:
            dest=ClientSheetDestinationStore(reader,initialize=False).get(approval.client_id,approval.destination_id)
            profile=ClientDeliveryProfileStore(reader).get(approval.client_id,approval.destination_id)
            managed=OperatorClientStore(reader).get_for_profile(approval.client_id,approval.destination_id)
        return match_loaded_native_preparation(batch,projection,approval,now,dest,profile,managed)
    except Exception:  # noqa: BLE001 -- do not expose private receipt or registered client data.
        _hold()


def match_loaded_native_preparation(batch, projection, approval, now, dest, profile, managed):
    """Same proof check using the counted writer's already-loaded registration."""
    try:
        if not native_approval_matches(projection,approval,now):
            _hold()
        if (
            dest.status!="ready" or dest.purpose!="verified"
            or (dest.config_sha256,dest.spreadsheet_id,dest.sheet_id)!=(approval.destination_sha256,
                approval.spreadsheet_id,approval.sheet_id)
            or approval.action!=("append_one_with_date" if DELIVERED_ON in dest.column_mapping else "append_one")
            or profile.status!="active" or profile.delivery_mode!=_approval_delivery_mode(approval)
            or recurring_profile_control_sha256(profile,dest.config_sha256)!=projection.profile_control_sha256
            or managed is None or managed.sourcing_plan_id!=profile.sourcing_plan_id
            or managed.brief_revision!=projection.brief_revision or managed.brief_sha256!=projection.brief_sha256
        ):
            _hold()
        proof=projection.proof
        actual=native_prepared_proof(batch=batch,approval=projection.target,brief=managed.brief,
            expected_revision=managed.brief_revision,source=proof.source,board=proof.board,
            posting_id=proof.provider_posting_id,now=now)
        if actual!=proof:
            _hold()
        return True
    except Exception:  # noqa: BLE001 -- private registration/evidence remain redacted.
        _hold()
