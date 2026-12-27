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


def release_managed_receipt(*, repository, approval, authorize, clock):
    """Recheck current authority, release or reconcile, then prove the row.

    authorize is the protected caller's exact, repeatable approval check.
    It must bind every field including the generation, operation and deadline.
    Reconciliation may commit an already-visible journal, never send again.
    """
    try:
        return _release(repository, approval, authorize, clock)
    except Exception:  # noqa: BLE001 - keep all private errors inside this boundary
        _hold()


def _release(repository, approval, authorize, clock):
    session = _adapter.get()
    if (type(approval) is not ManagedReleaseApproval
            or approval.action not in ("append_one", "append_one_with_date", "reconcile_only")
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
            or batch.counts.needs_review_postings or request.managed_proof_delivery_mode is not None
            or not (request.brief_revision_id or "").startswith("operator-r")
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
        profile = profiles.get(approval.client_id, approval.destination_id)
        if profile.status != "active" or profile.delivery_mode != "review":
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
            result = finalize_daily_batch(**release)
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
