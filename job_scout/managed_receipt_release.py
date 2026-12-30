"""Release one independently approved generation on an already counted session.

The protected caller owns authorization and admission. Neither preparing a
batch, possessing its ID nor constructing this value authorizes a release.
No workflow, credential loader, alternate journal or automatic approval here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from job_scout.delivery_destinations import DELIVERED_ON, ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.export.batch_sheets import ClientSheetPublisher, GoogleSheetsGateway
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.postgres_connect import _adapter


class ManagedReleaseHeld(ValueError):
    """No private batch or provider details cross this boundary."""


def _hold():
    raise ManagedReleaseHeld("managed receipt release held") from None


@dataclass(frozen=True, repr=False)
class ManagedReleaseApproval:
    client_id: str
    profile_id: str
    destination_id: str
    destination_sha256: str
    spreadsheet_id: str
    sheet_id: int
    batch_id: str
    generation_id: str
    evaluation_id: str
    expires_at: datetime
    action: Literal["append_one", "append_one_with_date", "reconcile_only"]


@dataclass(frozen=True, repr=False)
class ManagedAutomaticReleaseApproval(ManagedReleaseApproval):
    """An explicit automatic-mode business scope; never inferred from Review."""

    delivery_mode: Literal["auto"] = "auto"


@dataclass(frozen=True, repr=False)
class StaticAutomaticReleaseApproval(ManagedReleaseApproval):
    """Distinct exact original file-profile authority; same registered writer."""

    profile_control_sha256: str
    plan_id: str
    brief_revision_id: str
    brief_sha256: str
    issued_at: datetime
    delivery_mode: Literal["static-auto-v1"] = "static-auto-v1"


def _approval_delivery_mode(approval):
    if type(approval) is ManagedReleaseApproval:
        return "review"
    if type(approval) is ManagedAutomaticReleaseApproval and approval.delivery_mode == "auto":
        return "auto"
    if type(approval) is StaticAutomaticReleaseApproval and approval.delivery_mode == "static-auto-v1":
        return "static-auto"
    _hold()


def _matches_prepared_delivery_mode(request, expected_mode):
    static_marker = getattr(request, "static_auto_prepared", None)
    if expected_mode == "review":
        return request.managed_proof_delivery_mode is None and static_marker is None
    if expected_mode == "static-auto":
        return (static_marker == "static-auto-v1"
                and request.managed_proof_delivery_mode is None and request.include_needs_review is False)
    return (expected_mode == "auto" and request.managed_proof_delivery_mode == "auto"
            and static_marker is None and request.include_needs_review is False)


def release_managed_receipt(*, repository, approval, authorize, clock, native_projection=None):
    """Recheck current authority, release or reconcile, then prove the row.

    authorize is the protected caller's exact, repeatable approval check.
    It must bind every field including the generation, operation and deadline.
    Reconciliation may commit an already-visible journal, never send again.
    """
    try:
        return _release(repository, approval, authorize, clock, native_projection=native_projection)
    except Exception:  # noqa: BLE001 - keep all private errors inside this boundary
        _hold()


def _release(repository, approval, authorize, clock, *, native_projection=None):
    expected_mode = _approval_delivery_mode(approval)
    if expected_mode != "auto" and native_projection is not None:
        _hold()
    static_control = None
    if expected_mode == "static-auto":
        from datetime import timedelta

        from job_scout.strict_generation_scope import Binding
        from job_scout.strict_release_guard import StaticAutoReleaseControl, active_binding

        if (
            type(approval.issued_at) is not datetime or approval.issued_at.tzinfo is not UTC
            or type(approval.expires_at) is not datetime or approval.expires_at.tzinfo is not UTC
            or not approval.issued_at <= clock() < approval.expires_at <= approval.issued_at + timedelta(minutes=10)
            or approval.action not in ("append_one", "append_one_with_date")
            or (approval.client_id, approval.destination_id) != ("nicocipher", "primary-jobs")
            or active_binding() != Binding(approval.client_id, approval.destination_id, approval.plan_id,
                                           "file", approval.brief_revision_id, approval.brief_sha256)
        ):
            _hold()
        static_control = StaticAutoReleaseControl(
            approval.batch_id, approval.generation_id, approval.evaluation_id,
            approval.profile_control_sha256, approval.destination_sha256,
            approval.issued_at, approval.expires_at,
        )
    if expected_mode == "auto" and approval.action != "reconcile_only":
        from job_scout.native_prepared_release_check import native_approval_matches

        if not native_approval_matches(native_projection,approval,clock()):
            _hold()
    session = _adapter.get()
    if (approval.action not in ("append_one", "append_one_with_date", "reconcile_only")
            or type(approval.sheet_id) is not int
            or not approval.generation_id
            or type(approval.expires_at) is not datetime or approval.expires_at.tzinfo is not UTC
            or type(repository) is not PostgresRepository or repository.initialized_only is not True
            or type(session) is not SequentialCountedRepositorySession or session._lease is not None
            or repository.database_url != session._database_url
            or delivery_profile_control_id(approval.client_id, approval.destination_id) != approval.profile_id):
        _hold()

    def check_authority():
        if (os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true" or _adapter.get() is not session
                or not session._active or session._failed or not session._same_thread()
                or session._expired() or authorize(approval) is not True):
            _hold()
        now = clock()
        if (type(now) is not datetime or now.tzinfo is not UTC
                or max(now, datetime.now(UTC)) >= approval.expires_at):
            _hold()

    check_authority()
    store = DailyBatchStore(repository, initialize=False)
    batch = store.get(approval.batch_id)
    profile = managed = None
    if expected_mode == "auto" and approval.action != "reconcile_only":
        from job_scout.operator_clients import OperatorClientStore
        from job_scout.teamtailor_discovery_preparation import registration_reads

        with registration_reads(repository) as reader:
            destination = ClientSheetDestinationStore(reader, initialize=False).get(approval.client_id, approval.destination_id)
            profile = ClientDeliveryProfileStore(reader).get(approval.client_id, approval.destination_id)
            managed = OperatorClientStore(reader).get_for_profile(approval.client_id, approval.destination_id)
    else:
        destination = ClientSheetDestinationStore(repository, initialize=False).get(
            approval.client_id, approval.destination_id,
        )
    request = batch.request
    if (destination.purpose != "verified" or destination.status != "ready"
            or destination.config_sha256 != approval.destination_sha256
            or destination.spreadsheet_id != approval.spreadsheet_id or destination.sheet_id != approval.sheet_id
            or request.client_id != approval.client_id or request.destination_id != approval.destination_id
            or request.destination != destination.logical_uri
            or request.destination_config_sha256 != approval.destination_sha256
            or batch.generation_id != approval.generation_id or request.evaluation_id != approval.evaluation_id
            or batch.selected_count != 1 or len(batch.items) != 1
            or batch.counts.needs_review_postings or not _matches_prepared_delivery_mode(request, expected_mode)
            or (expected_mode != "static-auto" and not (request.brief_revision_id or "").startswith("operator-r"))
            or (expected_mode == "static-auto" and
                (request.brief_revision_id, request.brief_sha256, request.match_scope_id) !=
                (approval.brief_revision_id, approval.brief_sha256, approval.brief_sha256))
            or request.max_posting_age_hours is None or request.max_posting_age_hours > 72
            or request.unknown_posting_age_policy != "reject"):
        _hold()
    # Native managed review-mode requests can include Review in the pool.
    # Require exactly one selected strong-proof posting, no Review decisions
    # and an explicit employer application URL. The existing writer rechecks
    # the evidence, decision, history and publication time under its lock.
    proof, = (
        p for p in (*(request.employer_publication_proofs or ()), *(request.ashby_publication_proofs or ()))
        if p.job_id == batch.items[0].representative_job_id
    )
    if not proof.application_url or not request.requires_strong_posting_proof(proof.source):
        _hold()
    journal = store.export_journal(batch.batch_id, expected_generation_id=approval.generation_id)
    fresh = journal == (None, None)
    if fresh:
        # The native lost-response path uses 19 more logical leases through
        # readback and replay. Never start it on a depleted verification session.
        if session._max_leases - session._leases < 19:
            _hold()
        # V2 uses a separate post-commit date projection. A one-append
        # approval alone must not authorize a second Google mutation.
        action = "append_one_with_date" if DELIVERED_ON in destination.column_mapping else "append_one"
        if approval.action != action or batch.status != "prepared":
            _hold()
        profiles = ClientDeliveryProfileStore(repository)
        if expected_mode == "auto":
            from job_scout.native_prepared_release_check import match_loaded_native_preparation

            if not match_loaded_native_preparation(batch,native_projection,approval,clock(),destination,profile,managed):
                _hold()
        else:
            profile = profiles.get(approval.client_id, approval.destination_id)
        if profile.status != "active" or profile.delivery_mode != (
            "auto" if expected_mode == "static-auto" else expected_mode
        ):
            _hold()
    elif not all(journal) or journal[0] == journal[1]:
        _hold()

    def authorize_write():
        if not fresh or approval.action != action:
            _hold()
        check_authority()

    gateway = GoogleSheetsGateway(registration=destination, authorize_write=authorize_write,
                                  approved_link=proof.application_url)
    release = {"repository": repository, "batch_id": batch.batch_id, "sheets_gateway": gateway,
                   "expected_generation_id": approval.generation_id}
    result = batch
    if fresh:
        checked, _, _ = profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
        if checked.generation_id != approval.generation_id or checked.request != request:
            _hold()
        check_authority()
        try:
            result = finalize_daily_batch(
                **release,
                **({"expected_profile_control_sha256": native_projection.profile_control_sha256}
                   if expected_mode == "auto" else {}),
                **({"static_auto_control": static_control} if expected_mode == "static-auto" else {}),
            )
        except RetryableDestinationConflict:
            if not gateway._append_attempted:
                _hold()
    if result.status != "delivered":
        # A missing acknowledgement can leave a durable before image even
        # when Google accepted the row. Never repeat the publish operation.
        check_authority()
        result = finalize_daily_batch(**release, reconcile_only=True, confirmed_existing_only=True)
    if result.status != "delivered" or result.delivered_at is None:
        _hold()

    # Re-read the committed generation via the ordinary duplicate path. It
    # must return the identical receipt without another attempt. Independently
    # reconstruct both journal digests and the mapped row from a fresh Sheet read.
    check_authority()
    sent = int(gateway._append_attempted)
    replay = finalize_daily_batch(**release, reconcile_only=True, confirmed_existing_only=True)
    replay_appends = int(gateway._append_attempted) - sent
    if replay != result or replay_appends:
        _hold()
    before, after = store.export_journal(batch.batch_id, expected_generation_id=approval.generation_id)
    publisher = ClientSheetPublisher(replay, gateway, destination)
    expected, = publisher._rows(store.export_rows(batch.batch_id))
    values = publisher._read()
    if (len(values) < 2 or publisher._digest(values[:-1]) != before or publisher._digest(values) != after
            or expected[destination.header.index(destination.column_mapping["Job Link"])] != proof.application_url
            or any(values[-1][i] != expected[i] for i in publisher.owned)):
        _hold()
    return {"confirmed_rows": 1, "append_attempts": sent,
            "replay_appends": replay_appends}
