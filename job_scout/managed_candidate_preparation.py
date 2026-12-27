"""Prepare one independently authenticated, encrypted US candidate.

The protected launcher must consume a dedicated counted preparation reservation
before constructing the initialized repository. Its repeatable, in-memory
authorize(approval, session) check must bind that very session and operation,
the authenticated source run and encrypted entry, reviewed board and employer, active
profile, exact destination, GET allowance and deadline. Neither an encrypted
entry nor a Sheet release marker grants preparation. No dispatch or publisher.
"""
from __future__ import annotations

import hashlib
import os
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_precharged_verification import (
    _request_deadline,
    _require_clear_destination,
    recurring_profile_control_sha256,
)
from job_scout.managed_recurring_verification import ManagedPreparation, _client, _counted
from job_scout.mandatory_only_match import blank_optional_preferences
from job_scout.operator_clients import OperatorClientStore
from job_scout.private_delivery_evidence import (
    MAX_DELIVERY_ENVELOPE_BYTES,
    open_private_delivery_evidence,
)
from job_scout.private_delivery_receiver import (
    PrivateDeliveryHeld,
    _hold,
    _parse_utc,
    _profile,
    _receipt_check,
    _receipt_scope_check,
    _receipt_scope_sha256,
    _ReceiptScope,
    _recheck_detail,
    _recheck_form,
    _stage_compact_prepared_receipt,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres_connect import _adapter
from job_scout.storage.shared_index_journal import _sha
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.teamtailor_discovery_preparation import registration_reads


@dataclass(frozen=True, repr=False, kw_only=True)
class ManagedCandidateApproval(_ReceiptScope):
    action: Literal["prepare_one"]
    profile_control_sha256: str
    reservation_id: str

    __repr__ = object.__repr__


def _uuid4(value):
    return type(value) is str and str(UUID(value, version=4)) == value


class _PreparationTransaction:
    """Keep compact job, scoped match and nonempty preparation in one Postgres transaction.

    The existing stores request their own contexts. Reuse the outer lease and
    its transaction-scoped writer lock until selection is checked. No HTTP here.
    """
    initialized_only = True

    def __init__(self, repository, connection):
        self._connection = connection
        self._upsert_jobs_in_connection = repository._upsert_jobs_in_connection
        self._scoped_match_row = repository._scoped_match_row

    def connect(self):
        return nullcontext(self._connection)


def _controls(repository, reader, scope, job):
    profile, destination = _profile(reader, scope)
    managed = OperatorClientStore(reader).get_for_profile(scope.client_id, scope.destination_id)
    if (managed is None or managed.sourcing_plan_id != profile.sourcing_plan_id
            or not blank_optional_preferences(managed.brief)
            or recurring_profile_control_sha256(profile, destination.config_sha256) != scope.profile_control_sha256
            or ClientDeliveryProfileStore(reader).remaining_today(profile, now=datetime.now(UTC)) < 1):
        _hold()
    _require_clear_destination(reader, scope.client_id, scope.destination_id)
    with reader.connect() as c:
        if c.execute(
            "SELECT 1 FROM jobs WHERE id=? OR (source=? AND source_board_id=? AND source_job_id=?)",
            (job.id, job.source, job.source_board_id, job.source_job_id),
        ).fetchone() or repository._is_historically_surfaced(
            c, job, scope.client_id, destination.logical_uri,
        ):
            _hold()
    return managed.brief


def prepare_managed_candidate(*, repository, approval, authorize, envelope, recipient_key):
    """Protected caller only. Return actual private IDs from the committed receipt."""
    try:
        return _prepare(repository, approval, authorize, envelope, recipient_key)
    except Exception:  # noqa: BLE001 -- never expose source, database or registered Sheet details.
        raise PrivateDeliveryHeld("managed candidate preparation held") from None


def _prepare(repository, scope, authorize, envelope, recipient_key):
    if (type(scope) is not ManagedCandidateApproval or scope.action != "prepare_one"
            or not _uuid4(scope.grant_id) or not _uuid4(scope.reservation_id)
            or scope.grant_id == scope.reservation_id or scope.allow_compact_prepare is not True
            or type(scope.managed_revision) is not int or scope.managed_revision < 1
            or type(scope.sheet_id) is not int or scope.sheet_id < 0
            or type(scope.max_employer_requests) is not int or scope.max_employer_requests not in (2, 3)
            or not all(_sha(d, 64) for d in (scope.destination_sha256, scope.profile_control_sha256,
                                             scope.brief_sha256, scope.managed_brief_sha256))
            or type(envelope) is not bytes or not 0 < len(envelope) <= MAX_DELIVERY_ENVELOPE_BYTES
            or hashlib.sha256(envelope).hexdigest() != scope.artifact_sha256):
        _hold()
    deadline = _parse_utc(scope.expires_at)
    session = _adapter.get()

    def permission():
        # Also safe while the single writer lease is open. The launcher must
        # check its pinned admission in memory, with no network or DB reads.
        if (_adapter.get() is not session or authorize(scope, session) is not True
                or _adapter.get() is not session or not session._active or session._failed
                or not session._same_thread() or session._expired()
                or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true" or datetime.now(UTC) >= deadline):
            _hold()

    def current():
        _counted(repository, deadline)
        permission()
        _counted(repository, deadline)

    current()
    # Registration, discovery store initialization, durable claim, pre-form
    # history check, atomic preparation and independent committed readback.
    if session._max_leases - session._leases < 6:
        _hold()
    evidence = open_private_delivery_evidence(
        recipient_key, envelope, run_id=scope.run_id, attempt=scope.attempt, head_sha=scope.head_sha,
    )
    deadline = min(deadline, _parse_utc(evidence.job.posted_at) + timedelta(hours=72),
                   _parse_utc(evidence.form_observed_at) + timedelta(hours=6))
    digest = _receipt_scope_sha256(scope)
    current()
    with registration_reads(repository) as reader:
        brief = _controls(repository, reader, scope, evidence.job)
        _receipt_scope_check(scope, digest, envelope, brief, datetime.now(UTC))
        _receipt_check(evidence, scope, brief, datetime.now(UTC))
    current()
    if not SourceDiscoveryStore(repository).claim_publication_grant(
        grant_id=scope.grant_id, policy_sha256=digest, expires_at=deadline,
        max_requests=scope.max_employer_requests, now=datetime.now(UTC),
    ):
        _hold()
    started = datetime.now(UTC)
    with _client() as client:
        transport = client._transport
        if not _direct_client(client, transport):
            _hold()

        def before_get(request):
            current()
            if client._transport is not transport:
                _hold()

        def on_response(response):
            if "retry-after" in response.headers:
                _hold()

        client.event_hooks["request"].append(before_get)
        client.event_hooks["response"].append(on_response)
        with _request_deadline(client, lambda: datetime.now(UTC), started, deadline,
                               max_requests=scope.max_employer_requests, reject_response_cookies=True) as physical:
            job, match, detail_at = _recheck_detail(client, scope, brief, evidence, started)
            if physical["accepted"] != 1 or physical["cookie_held"]:
                _hold()
            current()
            with registration_reads(repository) as reader:
                if _controls(repository, reader, scope, job) != brief:
                    _hold()
            form, form_at = _recheck_form(client, scope, evidence, job)
            if physical["accepted"] != 1 + form.requests or physical["cookie_held"]:
                _hold()
    current()
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        bound = _PreparationTransaction(repository, connection)
        permission()
        if _controls(repository, bound, scope, job) != brief:
            _hold()
        batch = _stage_compact_prepared_receipt(
            repository=bound, job=job, match=match, brief=brief, scope=scope, expiry=deadline,
            form=form, now=started, detail_observed_at=detail_at, form_observed_at=form_at,
            source_record_id=evidence.source_record_id,
        )
        if (batch.status != "prepared" or batch.selected_count != 1 or len(batch.items) != 1
                or batch.items[0].representative_job_id != job.id or not batch.generation_id
                or batch.request.evaluation_id != scope.grant_id or batch.counts.needs_review_postings):
            _hold()
        permission()
    current()
    stored = DailyBatchStore(repository, initialize=False).get(batch.batch_id)
    if stored != batch or datetime.now(UTC) >= deadline:
        _hold()
    return ManagedPreparation(1, physical["accepted"], 1, stored.batch_id, stored.generation_id,
                              stored.request.evaluation_id)
