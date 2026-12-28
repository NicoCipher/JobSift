"""Distinct bounded provider-backed preparation, never a Sheet-release authority.

The protected host must independently authenticate the source artifact, current
owner/staging run and consume a separately approved durable stage claim. Reuse
existing counted native admission and the existing committed-generation writer.
"""

from __future__ import annotations

import hashlib
import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.managed_candidate_preparation import (
    ManagedCandidateApproval,
    ManagedCandidateReceipt,
    _target_digest,
    prepare_managed_candidate,
)
from job_scout.neon_counted_connector import _CountedNativeTransport
from job_scout.neon_project_meter import (
    ProjectTransferObservation,
    read_free_plan_observation,
    read_project_transfer_observation,
)
from job_scout.neon_provider_backed_pilot import (
    _PILOT_END,
    _PROVIDER_CAP,
    MAX_PILOT_BYTES,
    PILOT_MARGIN_BYTES,
    _binding_digest,
    _digest,
    _free_plan_valid,
    _hold,
    _observation_digest,
    _utc,
)
from job_scout.neon_transfer_budget import _hex
from job_scout.private_delivery_evidence import (
    MAX_DELIVERY_ENVELOPE_BYTES,
    open_private_delivery_evidence,
)
from job_scout.private_delivery_receiver import _parse_utc
from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _derive,
    _json,
    _parse,
    _unb64,
    recipient_public_key,
    validate_private_report_recipient,
)
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.daily_batches import canonical


@dataclass(frozen=True, repr=False)
class ProviderPreparationScope:
    org_id: str
    project_id: str
    stage_run_id: str
    stage_head_sha: str
    approval_sha256: str
    source_artifact_sha256: str
    source_artifact_pin_sha256: str
    host_pin_sha256: str
    marker_pin_sha256: str
    source_recipient_sha256: str
    receipt_recipient_sha256: str
    binding_sha256: str
    upstream_ip_sha256: str
    approved_at: datetime
    deadline: datetime
    max_bytes: int
    client_age_hours: int


@dataclass(frozen=True, repr=False)
class ConsumedProviderPreparation:
    scope: ProviderPreparationScope
    observation_sha256: str
    consumed_at: datetime
    reservation_id: str


def _scope_valid(scope, now):
    return (
        type(scope) is ProviderPreparationScope
        and _utc(now)
        and _utc(scope.approved_at)
        and _utc(scope.deadline)
        and datetime(2026, 12, 27, 19, 47, 27, tzinfo=UTC)
        <= scope.approved_at
        <= now
        < scope.deadline
        < _PILOT_END
        and scope.deadline <= scope.approved_at + timedelta(minutes=10)
        and type(scope.org_id) is str
        and bool(scope.org_id)
        and scope.org_id == scope.org_id.strip()
        and scope.project_id == "withered-sound-28731894"
        and type(scope.stage_run_id) is str
        and scope.stage_run_id.isascii()
        and scope.stage_run_id.isdecimal()
        and not scope.stage_run_id.startswith("0")
        and 1 <= len(scope.stage_run_id) <= 19
        and _hex(scope.stage_head_sha, 40)
        and all(
            _hex(value, 64)
            for value in (
                scope.approval_sha256,
                scope.source_artifact_sha256,
                scope.source_artifact_pin_sha256,
                scope.host_pin_sha256,
                scope.marker_pin_sha256,
                scope.source_recipient_sha256,
                scope.receipt_recipient_sha256,
                scope.binding_sha256,
                scope.upstream_ip_sha256,
            )
        )
        and type(scope.max_bytes) is int
        and 0 < scope.max_bytes <= MAX_PILOT_BYTES
        and type(scope.client_age_hours) is int
        and 1 <= scope.client_age_hours <= 720
    )


def _meter_valid(scope, observation, now):
    return (
        _scope_valid(scope, now)
        and type(observation) is ProjectTransferObservation
        and (observation.org_id, observation.project_id) == (scope.org_id, scope.project_id)
        and observation.period_start == datetime(2026, 12, 1, tzinfo=UTC)
        and observation.period_end == _PILOT_END
        and _utc(observation.metadata_updated_at)
        and _utc(observation.captured_at)
        and observation.period_start
        <= observation.metadata_updated_at
        <= observation.captured_at
        <= now
        and timedelta(0) <= now - observation.captured_at <= timedelta(minutes=1)
        and type(observation.provider_cap_bytes) is int
        and observation.provider_cap_bytes == _PROVIDER_CAP
        and type(observation.used_bytes) is int
        and observation.used_bytes >= 0
        and observation.used_bytes + scope.max_bytes + PILOT_MARGIN_BYTES <= _PROVIDER_CAP
    )


def _source_deadline(scope, approval, envelope, source_key, receipt_recipient, now):
    if (
        not _scope_valid(scope, now)
        or type(approval) is not ManagedCandidateApproval
        or approval.action != "prepare_one"
        or type(approval.attempt) is not int
        or approval.attempt != 1
        or type(approval.run_id) is not int
        or str(approval.run_id) == scope.stage_run_id
        or not _hex(approval.head_sha, 40)
        or approval.provider not in {"lever", "smartrecruiters"}
        or approval.artifact_sha256 != scope.source_artifact_sha256
        or type(envelope) is not bytes
        or not 0 < len(envelope) <= MAX_DELIVERY_ENVELOPE_BYTES
        or type(receipt_recipient) is not str
        or hashlib.sha256(envelope).hexdigest() != scope.source_artifact_sha256
        or _digest(asdict(approval)) != scope.approval_sha256
        or approval.allow_compact_prepare is not True
        or type(approval.max_employer_requests) is not int
        or approval.max_employer_requests not in (2, 3)
        or type(approval.sheet_id) is not int
        or approval.sheet_id < 0
        or type(approval.managed_revision) is not int
        or approval.managed_revision < 1
        or not _hex(approval.managed_brief_sha256, 64)
        or not _hex(approval.profile_control_sha256, 64)
        or scope.source_recipient_sha256 == scope.receipt_recipient_sha256
        or not _hex(approval.destination_sha256, 64)
        or not _hex(approval.brief_sha256, 64)
        or str(UUID(approval.reservation_id, version=4)) != approval.reservation_id
        or str(UUID(approval.grant_id, version=4)) != approval.grant_id
        or approval.grant_id == approval.reservation_id
        or hashlib.sha256(recipient_public_key(source_key).encode()).hexdigest()
        != scope.source_recipient_sha256
        or hashlib.sha256(receipt_recipient.encode()).hexdigest() != scope.receipt_recipient_sha256
    ):
        _hold()
    validate_private_report_recipient(receipt_recipient, run_id=int(scope.stage_run_id), attempt=1)
    evidence = open_private_delivery_evidence(
        source_key, envelope, run_id=approval.run_id, attempt=1, head_sha=approval.head_sha
    )
    if (
        evidence.source != "headcountlabs"
        or evidence.job.source != approval.provider
        or evidence.client_id != approval.client_id
        or evidence.brief_sha256 != approval.brief_sha256
        or evidence.job.source_board_id != approval.board
        or evidence.job.company != approval.company
    ):
        _hold()
    posted, verified = _parse_utc(evidence.job.posted_at), _parse_utc(evidence.form_observed_at)
    deadline = min(
        _parse_utc(approval.expires_at),
        posted + timedelta(hours=min(72, scope.client_age_hours)),
        verified + timedelta(hours=6),
        _PILOT_END,
    )
    if not posted <= verified <= scope.approved_at <= now < scope.deadline <= deadline:
        _hold()
    return deadline


_RECEIPT_TIME_FIELDS = ("published_at", "verified_at", "proof_expires_at", "observation_expires_at")
_MAX_RECEIPT_BYTES = 4096
_MAX_RECEIPT_ENVELOPE = 8192


def _receipt_context(scope, approval, recipient):
    if (
        type(scope) is not ProviderPreparationScope
        or type(approval) is not ManagedCandidateApproval
        or approval.action != "prepare_one"
        or _digest(asdict(approval)) != scope.approval_sha256
        or approval.artifact_sha256 != scope.source_artifact_sha256
        or scope.source_recipient_sha256 == scope.receipt_recipient_sha256
        or hashlib.sha256(recipient.encode()).hexdigest() != scope.receipt_recipient_sha256
    ):
        _hold()
    validate_private_report_recipient(recipient, run_id=int(scope.stage_run_id), attempt=1)
    return {
        "version": "private-preparation-receipt-v1",
        "purpose": "committed-generation-not-release",
        "scope_sha256": _digest(asdict(scope)),
        "approval_sha256": scope.approval_sha256,
        "stage_run_id": scope.stage_run_id,
        "stage_head_sha": scope.stage_head_sha,
        "stage_attempt": 1,
        "source_run_id": approval.run_id,
        "source_head_sha": approval.head_sha,
        "source_attempt": approval.attempt,
        "source_artifact_sha256": scope.source_artifact_sha256,
        "source_recipient_sha256": scope.source_recipient_sha256,
        "recipient": recipient,
    }


def _expected_batch_id(approval):
    return str(
        uuid5(
            NAMESPACE_URL,
            canonical(
                [
                    "daily-batch-v1",
                    approval.client_id,
                    "client-sheet://" + approval.destination_id,
                    "compact-" + approval.grant_id,
                ]
            ),
        )
    )


def _canonical_uuid4(value):
    return type(value) is str and str(UUID(value, version=4)) == value


def _receipt_payload(scope, approval, receipt, sealed_at):
    if (
        not _scope_valid(scope, sealed_at)
        or type(receipt) is not ManagedCandidateReceipt
        or type(receipt.observed) is not int
        or receipt.observed != 1
        or type(receipt.prepared) is not int
        or receipt.prepared != 1
        or type(receipt.employer_requests) is not int
        or receipt.employer_requests not in (2, 3)
        or receipt.employer_requests > approval.max_employer_requests
        or receipt.batch_id != _expected_batch_id(approval)
        or not _canonical_uuid4(receipt.generation_id)
        or receipt.evaluation_id != approval.grant_id
        or receipt.source != approval.provider
        or receipt.brief_revision_id != f"operator-r{approval.managed_revision}"
        or receipt.brief_sha256 != approval.managed_brief_sha256
        or not _hex(receipt.candidate_sha256, 64)
        or receipt.target_sha256
        not in (
            _target_digest(approval, "append_one"),
            _target_digest(approval, "append_one_with_date"),
        )
        or not all(_utc(getattr(receipt, name)) for name in _RECEIPT_TIME_FIELDS)
        or type(receipt.request_age_hours) is not int
        or not 1 <= receipt.request_age_hours <= 72
        or type(receipt.client_age_hours) is not int
        or receipt.client_age_hours != scope.client_age_hours
        or not receipt.published_at <= scope.approved_at <= receipt.verified_at <= sealed_at
        or receipt.proof_expires_at != receipt.observation_expires_at
        or not sealed_at
        < receipt.proof_expires_at
        <= min(
            _parse_utc(approval.expires_at),
            receipt.verified_at + timedelta(hours=6),
            receipt.published_at + timedelta(hours=72),
        )
        or sealed_at
        >= receipt.published_at
        + timedelta(hours=min(72, receipt.request_age_hours, receipt.client_age_hours))
    ):
        _hold()
    payload = asdict(receipt)
    for name in _RECEIPT_TIME_FIELDS:
        payload[name] = payload[name].isoformat()
    raw = _json({"sealed_at": sealed_at.isoformat(), "receipt": payload})
    if len(raw) > _MAX_RECEIPT_BYTES:
        _hold()
    return raw


def _seal_committed_receipt(scope, approval, receipt, recipient, sealed_at):
    raw = _receipt_payload(scope, approval, receipt, sealed_at)
    header = _receipt_context(scope, approval, recipient)
    public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
    ephemeral = X25519PrivateKey.generate()
    nonce = os.urandom(12)
    header.update(ephemeral=recipient_public_key(ephemeral), nonce=_b64(nonce))
    aad = _json(header)
    envelope = _json(
        {
            **header,
            "ciphertext": _b64(AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)),
        }
    )
    if len(envelope) > _MAX_RECEIPT_ENVELOPE:
        _hold()
    return envelope


def open_committed_preparation(scope, approval, recipient_key, envelope, now):
    """Decrypt only the exact independently authenticated preparation; grants no release authority."""
    try:
        recipient = recipient_public_key(recipient_key)
        expected = _receipt_context(scope, approval, recipient)
        body = _parse(envelope, _MAX_RECEIPT_ENVELOPE)
        if set(body) != set(expected) | {"ephemeral", "nonce", "ciphertext"} or any(
            type(body[k]) is not type(v) or body[k] != v for k, v in expected.items()
        ):
            _hold()
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=_MAX_RECEIPT_BYTES + 16)
        aad = _json({k: v for k, v in body.items() if k != "ciphertext"})
        raw = AESGCM(_derive(recipient_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        payload = _parse(raw, _MAX_RECEIPT_BYTES)
        if set(payload) != {"sealed_at", "receipt"}:
            _hold()
        sealed_at = _parse_utc(payload["sealed_at"])
        fields = payload["receipt"]
        for name in _RECEIPT_TIME_FIELDS:
            fields[name] = _parse_utc(fields[name])
        receipt = ManagedCandidateReceipt(**fields)
        if (
            _receipt_payload(scope, approval, receipt, sealed_at) != raw
            or not _utc(now)
            or not sealed_at
            <= now
            < min(
                receipt.proof_expires_at,
                receipt.observation_expires_at,
                receipt.published_at
                + timedelta(hours=min(72, receipt.request_age_hours, receipt.client_age_hours)),
            )
        ):
            _hold()
        return receipt
    except Exception:  # noqa: BLE001 -- private receipt errors are held and redacted.
        _hold()


class _PreparationTransport(_CountedNativeTransport):
    """A distinct consumed claim cannot be borrowed by the release transport."""

    def __init__(self, *, binding, scope, receipt, deadline, dial, driver, clock):
        if type(receipt) is not ConsumedProviderPreparation or receipt.scope != scope:
            _hold()
        super().__init__(
            binding=binding,
            ceiling=scope.max_bytes,
            deadline=deadline,
            dial=dial,
            driver=driver,
            clock=clock,
        )
        self._bound = True
        self._opened = False
        self._one_open = threading.Lock()

    def __call__(self, *, site, database_url, **kwargs):
        with self._one_open:
            if self._opened:
                _hold()
            self._opened = True
        return super().__call__(site=site, database_url=database_url, **kwargs)


def prepare_provider_backed_candidate(
    *,
    scope,
    approval,
    envelope,
    source_key,
    receipt_recipient,
    authorize,
    consume_once,
    meter_client,
    meter_api_key,
    load_binding,
    dial,
    driver,
    clock,
    monotonic=time.monotonic,
):
    """One actual stage via the existing writer. No separate candidate or Sheet writer.

    The callable authorization and claim are trusted protected-host boundaries,
    never untrusted workflow inputs. An actual issuer must use a separate stage
    claim and verified current source artifact; no production entrypoint here.
    """
    try:
        from psycopg.rows import dict_row

        from job_scout.storage.postgres import PostgresRepository

        before = clock()
        if (
            not _scope_valid(scope, before)
            or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
            or not callable(authorize)
            or not callable(consume_once)
            or authorize(scope, approval) is not True
        ):
            _hold()
        source_deadline = _source_deadline(
            scope, approval, envelope, source_key, receipt_recipient, before
        )
        free_plan = read_free_plan_observation(
            meter_client, api_key=meter_api_key, expected_org_id=scope.org_id, clock=clock
        )
        if not _free_plan_valid(scope, free_plan, clock()):
            _hold()
        observation = read_project_transfer_observation(
            meter_client,
            api_key=meter_api_key,
            expected_org_id=scope.org_id,
            expected_project_id=scope.project_id,
            expected_provider_cap_bytes=_PROVIDER_CAP,
            clock=clock,
        )
        observed = clock()
        if (
            not _meter_valid(scope, observation, observed)
            or not _free_plan_valid(scope, free_plan, observed)
            or not before
            <= free_plan.captured_at
            <= observation.captured_at
            <= observed
            < source_deadline
            or authorize(scope, approval) is not True
        ):
            _hold()
        receipt = consume_once(scope, observation, free_plan, observed)
        at = clock()
        if (
            type(receipt) is not ConsumedProviderPreparation
            or receipt.scope != scope
            or receipt.reservation_id != approval.reservation_id
            or receipt.observation_sha256 != _observation_digest(observation, free_plan)
            or not _utc(receipt.consumed_at)
            or not observed <= receipt.consumed_at <= at
            or not _meter_valid(scope, observation, at)
            or not _free_plan_valid(scope, free_plan, at)
            or authorize(scope, approval) is not True
        ):
            _hold()
        binding = load_binding()
        if _binding_digest(binding) != scope.binding_sha256:
            _hold()
        latest = at
        clock_lock = threading.Lock()

        def checked_clock():
            nonlocal latest
            with clock_lock:
                now = clock()
                if (
                    not _scope_valid(scope, now)
                    or now < latest
                    or authorize(scope, approval) is not True
                ):
                    _hold()
                latest = now
                return now

        before_transport = checked_clock()
        if not _meter_valid(scope, observation, before_transport) or not _free_plan_valid(
            scope, free_plan, before_transport
        ):
            _hold()

        def checked_dial(target, timeout):
            now = checked_clock()
            if (
                target != binding.target
                or not _meter_valid(scope, observation, now)
                or not _free_plan_valid(scope, free_plan, now)
            ):
                _hold()
            bound = min(
                timeout,
                (scope.deadline - now).total_seconds(),
                (observation.captured_at + timedelta(minutes=1) - now).total_seconds(),
                (free_plan.captured_at + timedelta(minutes=1) - now).total_seconds(),
            )
            if not math.isfinite(bound) or bound <= 0:
                _hold()
            return dial(target, bound)

        deadline = monotonic() + (scope.deadline - before_transport).total_seconds()
        if not math.isfinite(deadline):
            _hold()
        transport = _PreparationTransport(
            binding=binding,
            scope=scope,
            receipt=receipt,
            deadline=deadline,
            dial=checked_dial,
            driver=driver,
            clock=monotonic,
        )
        with (
            transport,
            SequentialCountedRepositorySession(
                controlled_connector=transport,
                database_url=binding.database_url,
                row_factory=dict_row,
                clock=checked_clock,
                deadline=scope.deadline,
                max_leases=8,
            ) as session,
        ):
            repository = PostgresRepository(binding.database_url, initialized_only=True)
            result = prepare_managed_candidate(
                repository=repository,
                approval=approval,
                authorize=lambda actual, actual_session: (
                    actual == approval
                    and actual_session is session
                    and authorize(scope, actual) is True
                ),
                envelope=envelope,
                recipient_key=source_key,
            )
        if (
            transport.counters[0] != 1
            or sum(transport.counters[1:]) > scope.max_bytes
            or type(result) is not ManagedCandidateReceipt
            or result.prepared != 1
            or result.observed != 1
            or result.source != approval.provider
            or not result.batch_id
            or not result.generation_id
            or not result.evaluation_id
            or result.employer_requests not in (2, 3)
            or result.employer_requests > approval.max_employer_requests
        ):
            _hold()
        # Only after successful writer readback and closure of both native
        # session and counted transport; never return the private raw receipt.
        sealed_at = checked_clock()
        return _seal_committed_receipt(scope, approval, result, receipt_recipient, sealed_at), sum(
            transport.counters[1:]
        )
    except Exception:  # noqa: BLE001 -- redacted hold, no retry.
        _hold()
