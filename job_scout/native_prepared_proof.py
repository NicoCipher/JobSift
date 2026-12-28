"""Private typed commitment for a prepared native employer proof.

This projection is not a release approval or an employer grant. It makes no
requests or writes, and does not replace the existing finalizer's live stored
job, permission, freshness, client, history and application evidence checks.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.delivery_destinations import logical_destination
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.daily_batch import DailyBatchResult
from job_scout.domain.models import SearchBrief, UnknownEligibilityPolicy
from job_scout.managed_receipt_release import (
    ManagedAutomaticReleaseApproval,
    ManagedReleaseApproval,
    _approval_delivery_mode,
    _matches_prepared_delivery_mode,
)
from job_scout.neon_provider_backed_pilot import _candidate_digest, _digest, _hold
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.posting_freshness import (
    AshbyPublicationProof,
    BreezyPublicationProof,
    GemPublicationProof,
    PersonioPublicationProof,
    PinpointPublicationProof,
    RecruiteePublicationProof,
    TeamtailorPublicationProof,
    WorkablePublicationProof,
)

_NATIVE = {
    'ashby': AshbyPublicationProof,
    'gem': GemPublicationProof,
    'workable': WorkablePublicationProof,
    'teamtailor': TeamtailorPublicationProof,
    'pinpoint': PinpointPublicationProof,
    'personio': PersonioPublicationProof,
    'breezy': BreezyPublicationProof,
    'recruitee': RecruiteePublicationProof,
}


@dataclass(frozen=True, repr=False)
class NativePreparedProof:
    source: str
    board: str
    provider_posting_id: str
    proof_sha256: str
    candidate_sha256: str
    earliest_publication_at: datetime
    latest_publication_at: datetime
    verified_at: datetime
    observation_expires_at: datetime | None
    deadline: datetime


def native_prepared_proof(*, batch, approval, brief, expected_revision, source, board, posting_id, now):
    """Exact native proof and effective age, retaining calendar intervals."""
    try:
        if (
            type(batch) is not DailyBatchResult or type(approval) not in (ManagedReleaseApproval, ManagedAutomaticReleaseApproval)
            or type(brief) is not SearchBrief or type(now) is not datetime or now.tzinfo is not UTC
            or type(expected_revision) is not int or expected_revision < 1 or source not in _NATIVE
            or not all(type(s) is str and s and s == s.strip() for s in (source, board, posting_id))
        ):
            _hold()
        r=batch.request
        if (
            approval.action not in ('append_one','append_one_with_date') or batch.status != 'prepared'
            or batch.delivered_at is not None or batch.selected_count != 1 or len(batch.items) != 1
            or r.requested_quota != 1 or batch.counts.needs_review_postings
            or not _matches_prepared_delivery_mode(r, _approval_delivery_mode(approval))
            or r.destination != logical_destination(approval.destination_id)
            or delivery_profile_control_id(approval.client_id, approval.destination_id) != approval.profile_id
            or r.brief_revision_id != f'operator-r{expected_revision}'
            or r.brief_sha256 != provisioning_payload_sha256(brief.model_dump(mode='json'))
            or brief.client_id != approval.client_id
            or r.unknown_posting_age_policy is not UnknownEligibilityPolicy.REJECT
            or type(r.max_posting_age_hours) is not int or not 1 <= r.max_posting_age_hours <= 72
            or type(brief.posting_freshness.max_age_hours) is not int
            or not 1 <= brief.posting_freshness.max_age_hours <= 720
        ):
            _hold()
        candidate = _candidate_digest(batch, approval)
        proof, = (
            p for p in (*(r.ashby_publication_proofs or ()), *(r.employer_publication_proofs or ()))
            if p.job_id == batch.items[0].representative_job_id
        )
        if (
            type(proof) is not _NATIVE[source]
            or (proof.source, proof.board, proof.provider_posting_id) != (source, board, posting_id)
            or not proof.application_url or proof.application_evidence != 'visible_application_controls'
            or not r.requires_strong_posting_proof(source)
        ):
            _hold()
        if type(proof) is RecruiteePublicationProof:
            earliest, latest = proof.earliest_possible, proof.latest_possible
        else:
            earliest = latest = proof.publication_at
        times = (earliest, latest, proof.verified_at, r.freshness_evaluated_at,
                 batch.assembled_at, approval.expires_at)
        if not all(type(t) is datetime and t.utcoffset() is not None for t in times):
            _hold()
        if not earliest <= latest <= proof.verified_at <= r.freshness_evaluated_at <= batch.assembled_at <= now:
            _hold()
        ends = [
            approval.expires_at, proof.verified_at + timedelta(hours=6),
            earliest + timedelta(hours=min(72,r.max_posting_age_hours,brief.posting_freshness.max_age_hours)),
        ]
        if r.observation_expires_at is not None:
            if type(r.observation_expires_at) is not datetime or r.observation_expires_at.utcoffset() is None:
                _hold()
            ends.append(r.observation_expires_at)
        if type(proof) in (PinpointPublicationProof, PersonioPublicationProof, BreezyPublicationProof) and proof.valid_through is not None:
            ends.append(proof.valid_through)
        deadline = min(ends).astimezone(UTC)
        if not now < deadline:
            _hold()
        return NativePreparedProof(
            source, board, posting_id, _digest(proof.model_dump(mode='json')), candidate,
            earliest.astimezone(UTC), latest.astimezone(UTC), proof.verified_at.astimezone(UTC),
            r.observation_expires_at.astimezone(UTC) if r.observation_expires_at is not None else None,
            deadline,
        )
    except Exception:  # noqa: BLE001 -- never leak candidate or client data.
        _hold()


@dataclass(frozen=True, repr=False)
class NativePreparationProjection:
    """Private, non-authorizing commitments from the already committed batch."""

    target: ManagedReleaseApproval | ManagedAutomaticReleaseApproval
    proof: NativePreparedProof
    target_sha256: str
    profile_control_sha256: str
    brief_revision: int
    brief_sha256: str
    registry_sha256: str
    reservation_id: str
    reservation_sha256: str


def committed_native_projection(*, batch, brief, managed_revision, destination, profile_id,
                                profile_control_sha256, registry_sha256, grant, now):
    """No new query, no release authority; exact existing generation only.

    The caller must retain this only in private memory until its counted
    session and physical transport both close successfully.
    """
    from uuid import UUID

    from job_scout.delivery_destinations import DELIVERED_ON, ClientSheetDestination
    from job_scout.storage.shared_index_journal import _sha
    from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

    try:
        if (
            type(destination) is not ClientSheetDestination or type(grant) is not PublicationPreparationGrant
            or destination.client_id != brief.client_id or grant.client_id != brief.client_id
            or destination.status != "ready" or destination.purpose != "verified"
            or destination.destination_id != grant.config.destination_id
            or destination.config_sha256 != grant.destination_sha256
            or grant.profile_id != profile_id
            or not _sha(profile_control_sha256,64) or not _sha(registry_sha256,64)
            or not _sha(grant.reservation_sha256,64)
            or str(UUID(grant.reservation_id,version=4)) != grant.reservation_id
            or grant.brief_sha256 != provisioning_payload_sha256(brief.model_dump(mode="json"))
        ):
            _hold()
        # This tuple is a target commitment, not permission to release.
        if type(grant.config.prepare_for_auto_profile) is not bool:
            _hold()
        target_type = (ManagedAutomaticReleaseApproval if grant.config.prepare_for_auto_profile
                       else ManagedReleaseApproval)
        target=target_type(
            brief.client_id,profile_id,destination.destination_id,destination.config_sha256,
            destination.spreadsheet_id,destination.sheet_id,batch.batch_id,batch.generation_id,
            batch.request.evaluation_id,grant.expires_at,
            "append_one_with_date" if DELIVERED_ON in destination.column_mapping else "append_one",
        )
        item,=batch.items
        proof,=(
            p for p in (*(batch.request.ashby_publication_proofs or ()),*(batch.request.employer_publication_proofs or ()))
            if p.job_id==item.representative_job_id
        )
        if ((proof.source,proof.board) not in {(src,board) for src,boards in grant.provider_boards for board in boards}
                or type(proof) is not _NATIVE.get(proof.source)):
            _hold()
        evidence=native_prepared_proof(batch=batch,approval=target,brief=brief,expected_revision=managed_revision,
            source=proof.source,board=proof.board,posting_id=proof.provider_posting_id,now=now)
        return NativePreparationProjection(
            target,evidence,native_target_digest(target),
            profile_control_sha256,managed_revision,grant.brief_sha256,registry_sha256,
            grant.reservation_id,grant.reservation_sha256,
        )
    except Exception:  # noqa: BLE001 -- only a static hold crosses the boundary.
        _hold()


def native_target_digest(target):
    """Keep legacy Review commitments unchanged; automatic commitments bind mode."""
    mode = _approval_delivery_mode(target)
    value = {"client": target.client_id, "profile": target.profile_id,
        "destination": target.destination_id, "destination_sha256": target.destination_sha256,
        "spreadsheet": target.spreadsheet_id, "sheet": target.sheet_id, "action": target.action}
    if mode == "auto":
        value["delivery_mode"] = mode
    return _digest(value)
