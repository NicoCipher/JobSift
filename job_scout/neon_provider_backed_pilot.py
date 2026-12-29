"""One separately approved provider-backed receipt release, not strict ledger admission.

The independent protected host must pin an exact owner-approved run, already
verified one-row receipt and database binding, consume that authorization
durably exactly once, and verify the project's active free plan. This module
does not construct that authority, dispatch a run, or claim exact provider
billed-byte metering. The normal strict transfer guard remains unchanged.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from job_scout.neon_counted_connector import CountedDatabaseBinding, _CountedNativeTransport
from job_scout.neon_project_meter import (
    FreePlanObservation,
    ProjectTransferObservation,
    read_free_plan_observation,
    read_project_transfer_observation,
)
from job_scout.neon_transfer_budget import _hex
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession

# This one-time alternative is intentionally much smaller than the available
# reported allowance. The margin does not guarantee provider-meter finality.
MAX_PILOT_BYTES = 5_000_000
PILOT_MARGIN_BYTES = 50_000_000
_PROVIDER_CAP = 4_700_000_000
_PILOT_END = datetime(2027, 1, 1, tzinfo=UTC)


class ProviderPilotHeld(RuntimeError):
    """Fixed, redacted result. Never retry an unknown operation."""


def _hold():
    raise ProviderPilotHeld("provider-backed delivery pilot held") from None


def _utc(value):
    return type(value) is datetime and value.tzinfo is UTC


def _digest(value):
    def encode(item):
        if _utc(item):
            return item.isoformat()
        raise TypeError("invalid private record")
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=encode, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class ProviderPilotScope:
    """Independent, exact protected approval; constructing it grants nothing."""

    org_id: str
    project_id: str
    run_id: str
    head_sha: str
    approval_sha256: str
    candidate_sha256: str
    receipt_sha256: str
    binding_sha256: str
    approved_at: datetime
    deadline: datetime
    max_bytes: int
    prepared_evidence_sha256: str
    upstream_ip_sha256: str
    google_principal_sha256: str


@dataclass(frozen=True, repr=False)
class PreparedPilotEvidence:
    """Private evidence from an already authorized and prepared real generation."""

    source: str
    candidate_sha256: str
    receipt_sha256: str
    batch_id: str
    generation_id: str
    evaluation_id: str
    brief_revision_id: str
    brief_sha256: str
    published_at: datetime
    verified_at: datetime
    proof_expires_at: datetime
    observation_expires_at: datetime
    request_age_hours: int
    client_age_hours: int


@dataclass(frozen=True, repr=False)
class StaticPreparedPilotEvidence(PreparedPilotEvidence):
    """Separately pinned full native file-profile evidence, never compact Review."""

    delivery_mode: str = "static-auto-v1"


@dataclass(frozen=True, repr=False)
class ConsumedProviderPilot:
    scope: ProviderPilotScope
    observation_sha256: str
    consumed_at: datetime
    receipt_id: str


def _scope_valid(scope, now):
    return (
        type(scope) is ProviderPilotScope
        and _utc(now) and _utc(scope.approved_at) and _utc(scope.deadline)
        and datetime(2026, 12, 27, 19, 47, 27, tzinfo=UTC) <= scope.approved_at <= now
        < scope.deadline < _PILOT_END
        and scope.deadline <= scope.approved_at + timedelta(minutes=10)
        and type(scope.org_id) is str and bool(scope.org_id)
        and scope.org_id == scope.org_id.strip()
        and type(scope.project_id) is str and scope.project_id == "withered-sound-28731894"
        and type(scope.run_id) is str and scope.run_id.isascii()
        and 1 <= len(scope.run_id) <= 19
        and scope.run_id.isdecimal() and not scope.run_id.startswith("0")
        and _hex(scope.head_sha, 40)
        and all(_hex(value, 64) for value in (
            scope.approval_sha256, scope.candidate_sha256, scope.receipt_sha256, scope.binding_sha256,
            scope.prepared_evidence_sha256, scope.upstream_ip_sha256, scope.google_principal_sha256,
        ))
        and type(scope.max_bytes) is int and 0 < scope.max_bytes <= MAX_PILOT_BYTES
    )


def _observation_valid(scope, observation, now):
    return (
        _scope_valid(scope, now) and type(observation) is ProjectTransferObservation
        and (observation.org_id, observation.project_id) == (scope.org_id, scope.project_id)
        and observation.period_start == datetime(2026, 12, 1, tzinfo=UTC)
        and observation.period_end == _PILOT_END
        and _utc(observation.captured_at) and _utc(observation.metadata_updated_at)
        and observation.period_start <= observation.metadata_updated_at <= observation.captured_at <= now
        and timedelta(0) <= now - observation.captured_at <= timedelta(minutes=1)
        and type(observation.provider_cap_bytes) is int
        and observation.provider_cap_bytes == _PROVIDER_CAP
        and type(observation.used_bytes) is int and observation.used_bytes >= 0
        and observation.used_bytes + scope.max_bytes + PILOT_MARGIN_BYTES <= _PROVIDER_CAP
    )


def _free_plan_valid(scope, free_plan, now):
    return (type(free_plan) is FreePlanObservation and free_plan.org_id == scope.org_id
            and _utc(now) and _utc(free_plan.captured_at)
            and timedelta(0) <= now - free_plan.captured_at <= timedelta(minutes=1))


def _observation_digest(observation, free_plan):
    return _digest({"transfer": asdict(observation), "free_plan": asdict(free_plan)})


def _binding_digest(binding):
    # Bind only target/role/database and CA bytes, never the password.
    if type(binding) is not CountedDatabaseBinding:
        _hold()
    binding.driver_parameters()
    ca = Path(binding.ca_file)
    if ca.stat().st_size > 2_000_000:
        _hold()
    return _digest({
        "target": asdict(binding.target), "database": binding.database, "role": binding.role,
        "ca_sha256": hashlib.sha256(ca.read_bytes()).hexdigest(),
    })


def _candidate_digest(batch, approval):
    """Bind the exact selected job and its strong proof, not just a batch ID."""
    request = batch.request
    if (
        batch.status != "prepared" or batch.batch_id != approval.batch_id
        or batch.generation_id != approval.generation_id
        or request.evaluation_id != approval.evaluation_id
        or request.client_id != approval.client_id
        or request.destination_id != approval.destination_id
        or request.destination_config_sha256 != approval.destination_sha256
        or batch.selected_count != 1 or len(batch.items) != 1
    ):
        _hold()
    item, = batch.items
    proof, = (
        value for value in (*(request.employer_publication_proofs or ()), *(request.ashby_publication_proofs or ()))
        if value.job_id == item.representative_job_id
    )
    if not proof.application_url or not request.requires_strong_posting_proof(proof.source):
        _hold()
    return _digest({
        "batch": batch.batch_id, "generation": batch.generation_id,
        "request": request.model_dump(mode="json"),
        "selected": item.model_dump(mode="json"),
        "proof": proof.model_dump(mode="json"),
    })


def _prepared_evidence_valid(scope, approval, evidence, now):
    """Hold before consuming if a known prepared generation is absent or stale.

    The first narrow pilot supports only the existing compact core proof path.
    Its actual expires_at already incorporates the authorized employer grant,
    six-hour application proof window and original publication limit.
    """
    try:
        from job_scout.managed_receipt_release import (
            ManagedReleaseApproval,
            StaticAutomaticReleaseApproval,
        )

        static = type(approval) is StaticAutomaticReleaseApproval
        if static:
            if (type(evidence) is not StaticPreparedPilotEvidence
                    or evidence.delivery_mode != "static-auto-v1"
                    or approval.delivery_mode != "static-auto-v1"
                    or type(scope.max_bytes) is not int or not 0 < scope.max_bytes <= 1_000_000
                    or (approval.client_id, approval.destination_id) != ("nicocipher", "primary-jobs")
                    or (approval.brief_revision_id, approval.brief_sha256) !=
                    (evidence.brief_revision_id, evidence.brief_sha256)
                    or evidence.brief_revision_id.startswith("operator-r")
                    or evidence.source not in ("ashby", "gem", "workable", "teamtailor", "pinpoint", "personio", "breezy")
                    or not _utc(approval.issued_at) or approval.issued_at != scope.approved_at):
                return False
        elif type(approval) is not ManagedReleaseApproval or type(evidence) is not PreparedPilotEvidence:
            return False
        if (not _scope_valid(scope, now)
                or (not static and evidence.source not in ('lever', 'smartrecruiters'))
                or _digest(asdict(evidence)) != scope.prepared_evidence_sha256
                or evidence.candidate_sha256 != scope.candidate_sha256 or evidence.receipt_sha256 != scope.receipt_sha256
                or (evidence.batch_id, evidence.generation_id, evidence.evaluation_id) != (
                    approval.batch_id, approval.generation_id, approval.evaluation_id)
                or not evidence.generation_id or (not static and not evidence.brief_revision_id.startswith('operator-r'))
                or not _hex(evidence.brief_sha256,64)
                or not all(_utc(at) for at in (evidence.published_at, evidence.verified_at,
                    evidence.proof_expires_at, evidence.observation_expires_at, approval.expires_at))
                or type(evidence.request_age_hours) is not int or not 1 <= evidence.request_age_hours <= 72
                or type(evidence.client_age_hours) is not int or not 1 <= evidence.client_age_hours <= 720
                or not evidence.published_at <= evidence.verified_at <= scope.approved_at <= now
                or evidence.proof_expires_at != evidence.observation_expires_at):
            return False
        deadline = min(approval.expires_at, evidence.proof_expires_at,
                       evidence.verified_at + timedelta(hours=6), evidence.published_at + timedelta(
                           hours=min(72, evidence.request_age_hours, evidence.client_age_hours)), _PILOT_END)
        return now < scope.deadline <= deadline
    except (AttributeError, ValueError, TypeError, OverflowError):
        return False


def _matches_prepared_evidence(repository, batch, approval, scope, evidence, now):
    """Compare the pinned private timing with the actual stored generation before Sheets."""
    from job_scout.compact_core_proof import CoreCompactPublicationProof
    from job_scout.domain.models import SearchBrief
    from job_scout.operator_clients import provisioning_payload_sha256

    request = batch.request
    item, = batch.items
    proof, = (value for value in (*(request.employer_publication_proofs or ()), *(request.ashby_publication_proofs or ()))
              if value.job_id == item.representative_job_id)
    if type(evidence) is StaticPreparedPilotEvidence:
        from job_scout.managed_receipt_release import StaticAutomaticReleaseApproval
        from job_scout.posting_freshness import (
            EMPLOYER_PUBLICATION_PROOF_TYPES,
            AshbyPublicationProof,
        )
        from job_scout.strict_generation_scope import Binding
        from job_scout.strict_release_guard import active_binding, binding_files

        if (type(approval) is not StaticAutomaticReleaseApproval
                or not _prepared_evidence_valid(scope, approval, evidence, now)
                or request.static_auto_prepared != "static-auto-v1"
                or not isinstance(proof, (AshbyPublicationProof, *EMPLOYER_PUBLICATION_PROOF_TYPES))
                or isinstance(proof, CoreCompactPublicationProof) or proof.source != evidence.source
                or proof.publication_at is None
                or _candidate_digest(batch, approval) != evidence.candidate_sha256
                or (request.brief_revision_id, request.brief_sha256, request.max_posting_age_hours,
                    proof.publication_at, proof.verified_at) !=
                   (evidence.brief_revision_id, evidence.brief_sha256, evidence.request_age_hours,
                    evidence.published_at, evidence.verified_at)):
            _hold()
        binding = Binding(approval.client_id, approval.destination_id, approval.plan_id,
                          "file", approval.brief_revision_id, approval.brief_sha256)
        if active_binding() != binding:
            _hold()
        files = binding_files(binding)
        if files is None or hashlib.sha256(files.brief_json).hexdigest() != binding.digest:
            _hold()
        brief = SearchBrief.model_validate_json(files.brief_json)
        if brief.client_id != approval.client_id or brief.posting_freshness.max_age_hours != evidence.client_age_hours:
            _hold()
        proof_deadline = min(proof.verified_at + timedelta(hours=6),
                             proof.publication_at + timedelta(hours=min(72, evidence.request_age_hours, evidence.client_age_hours)))
        valid_through = getattr(proof, "valid_through", None)
        if valid_through is not None:
            proof_deadline = min(proof_deadline, valid_through)
        if evidence.proof_expires_at > proof_deadline:
            _hold()
        return
    if (not _prepared_evidence_valid(scope, approval, evidence, now)
            or type(proof) is not CoreCompactPublicationProof or proof.source != evidence.source
            or _candidate_digest(batch, approval) != evidence.candidate_sha256
            or (request.brief_revision_id, request.brief_sha256, request.max_posting_age_hours,
                request.observation_expires_at, proof.published_at, proof.verified_at, proof.expires_at) != (
                evidence.brief_revision_id, evidence.brief_sha256, evidence.request_age_hours,
                evidence.observation_expires_at, evidence.published_at, evidence.verified_at, evidence.proof_expires_at)):
        _hold()
    # One small exact client row under the existing counted session. The
    # immutable current brief may be stricter than the staged request.
    with repository.connect() as connection:
        row = connection.execute(
            'SELECT brief_revision,brief_sha256,search_brief_json FROM operator_clients WHERE client_id=? AND destination_id=?',
            (approval.client_id, approval.destination_id),
        ).fetchone()
        if (row is None or f"operator-r{row['brief_revision']}" != evidence.brief_revision_id
                or row['brief_sha256'] != evidence.brief_sha256
                or provisioning_payload_sha256(json.loads(row['search_brief_json'])) != evidence.brief_sha256):
            _hold()
        brief = SearchBrief.model_validate_json(row['search_brief_json'])
        if brief.posting_freshness.max_age_hours != evidence.client_age_hours:
            _hold()


class _ProviderPilotTransport(_CountedNativeTransport):
    """Separate type: cannot pass schedule-specific reservation admission."""

    def __init__(self, *, binding, scope, receipt, deadline, dial, driver, clock):
        if (type(receipt) is not ConsumedProviderPilot or receipt.scope != scope):
            _hold()
        super().__init__(binding=binding, ceiling=scope.max_bytes, deadline=deadline,
                         dial=dial, driver=driver, clock=clock)
        self._bound = True
        self._opened = False
        self._one_open = threading.Lock()

    def __call__(self, *, site, database_url, **kwargs):
        with self._one_open:
            if self._opened:
                _hold()
            self._opened = True
        return super().__call__(site=site, database_url=database_url, **kwargs)


def release_provider_backed_pilot(
    *, scope, approval, prepared_evidence, clock, monotonic=time.monotonic, authorize, consume_once,
    meter_client, meter_api_key, load_binding, dial, driver,
):
    """Separate owner policy, exact prepared receipt only; no sourcing or retry.

    authorize(scope, approval) must establish the actual current owner run pin,
    exact candidate independently. Free-plan status is independently read from Neon. consume_once
    durably consumes that specific approval after the verified control-plane
    read, before any database credentials are loaded. No real hosted issuer
    is installed by this module. The same existing release and duplicate path
    runs inside one byte-counted sequential native session.
    """
    try:
        from psycopg.rows import dict_row

        from job_scout.managed_receipt_release import (
            ManagedReleaseApproval,
            StaticAutomaticReleaseApproval,
            release_managed_receipt,
        )
        from job_scout.storage.daily_batches import DailyBatchStore
        from job_scout.storage.postgres import PostgresRepository

        before = clock()
        if (
            not _scope_valid(scope, before) or type(approval) not in (ManagedReleaseApproval, StaticAutomaticReleaseApproval)
            or approval.action not in ("append_one", "append_one_with_date")
            or not _utc(approval.expires_at) or scope.deadline > approval.expires_at
            or _digest(asdict(approval)) != scope.receipt_sha256
            or not _prepared_evidence_valid(scope, approval, prepared_evidence, before)
            or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
            or not callable(authorize) or not callable(consume_once)
            or authorize(scope, approval) is not True
        ):
            _hold()
        free_plan = read_free_plan_observation(meter_client, api_key=meter_api_key,
                                               expected_org_id=scope.org_id, clock=clock)
        if not _free_plan_valid(scope, free_plan, clock()):
            _hold()
        observation = read_project_transfer_observation(
            meter_client, api_key=meter_api_key, expected_org_id=scope.org_id,
            expected_project_id=scope.project_id, expected_provider_cap_bytes=_PROVIDER_CAP,
            clock=clock,
        )
        observed = clock()
        if (not _observation_valid(scope, observation, observed)
                or not before <= free_plan.captured_at <= observation.captured_at <= observed
                or not _free_plan_valid(scope, free_plan, observed)
                or not _prepared_evidence_valid(scope, approval, prepared_evidence, observed)):
            _hold()
        receipt = consume_once(scope, observation, free_plan, observed)
        at = clock()
        if (
            type(receipt) is not ConsumedProviderPilot or receipt.scope != scope
            or receipt.observation_sha256 != _observation_digest(observation, free_plan)
            or not _utc(receipt.consumed_at) or not observed <= receipt.consumed_at <= at
            or str(UUID(receipt.receipt_id, version=4)) != receipt.receipt_id
            or not _observation_valid(scope, observation, at)
            or not _free_plan_valid(scope, free_plan, at)
            or authorize(scope, approval) is not True
        ):
            _hold()
        binding = load_binding()
        if _binding_digest(binding) != scope.binding_sha256:
            _hold()
        if type(approval) is StaticAutomaticReleaseApproval and (
            binding.database != "jobsift" or binding.role != "jobsift_owner" or scope.max_bytes > 1_000_000
        ):
            _hold()
        latest = at
        clock_lock = threading.Lock()

        def checked_clock():
            nonlocal latest
            with clock_lock:
                now = clock()
                if (not _scope_valid(scope, now) or now < latest
                        or authorize(scope, approval) is not True):
                    _hold()
                latest = now
                return now

        before_transport = checked_clock()
        if (not _observation_valid(scope, observation, before_transport)
                or not _free_plan_valid(scope, free_plan, before_transport)):
            _hold()

        def checked_dial(target, timeout):
            # This is the last boundary before the sole external connection.
            now = checked_clock()
            if (target != binding.target or not _observation_valid(scope, observation, now)
                    or not _free_plan_valid(scope, free_plan, now)):
                _hold()
            bound = min(timeout, (scope.deadline - now).total_seconds(),
                        (observation.captured_at + timedelta(minutes=1) - now).total_seconds(),
                        (free_plan.captured_at + timedelta(minutes=1) - now).total_seconds())
            if not math.isfinite(bound) or bound <= 0:
                _hold()
            return dial(target, bound)

        remaining = (scope.deadline - before_transport).total_seconds()
        deadline = monotonic() + remaining
        if not math.isfinite(deadline):
            _hold()
        transport = _ProviderPilotTransport(
            binding=binding, scope=scope, receipt=receipt, deadline=deadline,
            dial=checked_dial, driver=driver, clock=monotonic,
        )
        with transport, SequentialCountedRepositorySession(
            controlled_connector=transport, database_url=binding.database_url,
            row_factory=dict_row, clock=checked_clock, deadline=scope.deadline,
            max_leases=32,
        ):
            repository = PostgresRepository(binding.database_url, initialized_only=True)
            store = DailyBatchStore(repository, initialize=False)
            batch = store.get(approval.batch_id)
            if (_candidate_digest(batch, approval) != scope.candidate_sha256
                    or store.export_journal(
                        approval.batch_id, expected_generation_id=approval.generation_id
                    ) != (None, None)):
                _hold()
            _matches_prepared_evidence(repository, batch, approval, scope, prepared_evidence, checked_clock())
            # Existing managed release rechecks the same immutable generation;
            # ordinary batch changes produce a new generation and are held.
            result = release_managed_receipt(
                repository=repository, approval=approval,
                authorize=lambda actual: actual == approval and authorize(scope, actual) is True,
                clock=checked_clock,
            )
        if (transport.counters[0] != 1 or sum(transport.counters[1:]) > scope.max_bytes
                or result.get("confirmed_rows") != 1 or result.get("append_attempts") not in (0, 1)
                or result.get("replay_appends") != 0):
            _hold()
        return {**result, "counted_transport_bytes": sum(transport.counters[1:]),
                "provider_reported_transfer_bytes": observation.used_bytes}
    except Exception:  # noqa: BLE001 -- no private details or retry.
        _hold()
