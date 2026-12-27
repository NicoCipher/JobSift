"""Pure, default-unused monthly transfer admission contract.

An independently trusted future adapter must obtain the actual provider meter,
verify scope/account and all concurrent consumers, and atomically reconcile and
reserve the full operation envelope *before* any connection. A positive result
here is only eligibility for that reservation, never permission to connect,
run an operation, or claim a hard provider-side transfer guarantee. There is no
live constructor, credential, connection, or scheduler here.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

TRANSFER_LIMIT_BYTES = 5_000_000_000
TRANSFER_CEILING_BYTES = 4_000_000_000
TRANSFER_RESERVE_BYTES = TRANSFER_LIMIT_BYTES - TRANSFER_CEILING_BYTES
# Owner-approved, one-time calendar window. This is the aggregate application
# threshold only, never an increase to a single-operation/pair reservation cap.
_DECEMBER_CONTROLLED_START = datetime(2026, 12, 27, 19, 41, 50, tzinfo=UTC)
_DECEMBER_CONTROLLED_END = datetime(2027, 1, 1, tzinfo=UTC)
_DECEMBER_CONTROLLED_CEILING = 4_700_000_000


def _approved_aggregate_ceiling(now):
    if _utc(now) and _DECEMBER_CONTROLLED_START <= now < _DECEMBER_CONTROLLED_END:
        return _DECEMBER_CONTROLLED_CEILING
    return TRANSFER_CEILING_BYTES


@dataclass(frozen=True)
class TransferEvidence:
    """Trusted current-month observation and conservative outstanding charges.

    Independent evidence must count every unreflected completed transfer and
    full remaining reservations for other/in-flight consumers. A meter that
    does not establish this scope and completeness is not sufficient. The
    booleans represent externally established proofs, not self-attestation
    by an arbitrary provider payload. Both identity fields remain private.
    """

    org_id: str = field(repr=False)
    project_id: str = field(repr=False)
    period_start: datetime
    period_end: datetime
    captured_at: datetime
    metadata_updated_at: datetime
    telemetry_confirmed: bool
    account_scope_confirmed: bool
    outstanding_complete: bool
    other_consumers_accounted: bool
    limit_bytes: int
    used_bytes: int
    outstanding_bytes: int


def _identity(value):
    return type(value) is str and bool(value) and value == value.strip()


def _utc(value):
    return type(value) is datetime and value.tzinfo is UTC


def _bytes(value, *, positive=False):
    return type(value) is int and int(positive) <= value <= TRANSFER_LIMIT_BYTES


def transfer_admission(
    evidence,
    *,
    expected_org_id,
    expected_project_id,
    now,
    operation_ceiling_bytes,
    operation_deadline,
):
    """Return a fixed eligibility/hold result, with no raw evidence in output.

    A trusted adapter must supply the expected identity independently from
    evidence and the deadline/ceiling from the entire proposed operation.
    No floats, estimates, absent usage fields, stale meter or uncertain
    outstanding counts qualify. Reserve atomically after this decision;
    monitor actual transfer and fail closed on uncertainty or an overrun.
    """
    if type(evidence) is not TransferEvidence:
        return "hold_evidence_unavailable"
    if not all(
        _identity(value)
        for value in (
            expected_org_id,
            expected_project_id,
            evidence.org_id,
            evidence.project_id,
        )
    ) or (evidence.org_id, evidence.project_id) != (expected_org_id, expected_project_id):
        return "hold_scope_unverified"
    if not all(
        value is True
        for value in (
            evidence.telemetry_confirmed,
            evidence.account_scope_confirmed,
            evidence.outstanding_complete,
            evidence.other_consumers_accounted,
        )
    ):
        return "hold_scope_unverified"
    if not all(
        _utc(value)
        for value in (
            now,
            operation_deadline,
            evidence.period_start,
            evidence.period_end,
            evidence.captured_at,
            evidence.metadata_updated_at,
        )
    ):
        return "hold_time_unverified"
    try:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
        if (evidence.period_start, evidence.period_end) != (start, end):
            return "hold_period_unverified"
        if not start <= evidence.metadata_updated_at <= evidence.captured_at <= now < end:
            return "hold_time_unverified"
        if now - evidence.captured_at > timedelta(
            minutes=15
        ) or now - evidence.metadata_updated_at > timedelta(minutes=30):
            return "hold_stale_evidence"
        if not now < operation_deadline < end:
            return "hold_operation_deadline"
    except (OverflowError, ValueError):
        return "hold_time_unverified"
    if (
        type(evidence.limit_bytes) is not int
        or evidence.limit_bytes != TRANSFER_LIMIT_BYTES
        or not _bytes(evidence.used_bytes)
        or not _bytes(evidence.outstanding_bytes)
        or not _bytes(operation_ceiling_bytes, positive=True)
    ):
        return "hold_bytes_unverified"
    if (
        operation_ceiling_bytes > TRANSFER_CEILING_BYTES
        or evidence.used_bytes + evidence.outstanding_bytes + operation_ceiling_bytes
        > _approved_aggregate_ceiling(now)
    ):
        return "hold_transfer_ceiling"
    return "eligible_for_reservation"


# A single compact, account/month-scoped ledger. This is a conservative
# append-only reservation model, not a provider meter or refund authority.
# Old unpublished vector prototype is retired; no deployed store is replaced.
MAX_SHARED_DEBITS = 4096
_SHARED_OPERATIONS = frozenset({
    ("automatic", ".github/workflows/refresh-live-inventory.yml", "schedule", "schedule-prepare"),
    ("automatic", ".github/workflows/live-source-discovery.yml", "schedule", "source-discovery"),
    ("manual", ".github/workflows/client-delivery-control.yml", "workflow_dispatch", "client-delivery-control"),
    ("manual", ".github/workflows/live-source-discovery.yml", "workflow_dispatch", "source-discovery"),
    ("maintenance", ".github/workflows/database-maintenance.yml", "schedule", "database-maintenance"),
    ("maintenance", ".github/workflows/database-maintenance.yml", "workflow_dispatch", "database-maintenance"),
})


def _hex(value, size):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{" + str(size) + "}", value) is not None and value != "0" * size


def _month(now):
    if not _utc(now):
        raise ValueError("transfer period held")
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


def _sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SharedTransferClaim:
    """Only an independently authenticated runtime may construct a claim.

    These fixed operation categories describe the existing workflow paths,
    not actual installed consumer authority. The digest binds operation
    parameters independently of the aggregate byte allowance.
    """
    repository_id: str
    workflow_path: str
    event_name: str
    ref: str
    run_id: str
    run_attempt: int
    head_sha: str
    consumer: str
    operation: str
    parameters_sha256: str = field(repr=False)
    org_id: str = field(repr=False)
    project_id: str = field(repr=False)
    period_start: datetime
    period_end: datetime
    operation_deadline: datetime
    operation_ceiling_bytes: int


@dataclass(frozen=True)
class SharedTransferDebit:
    """No job/client/account names in the per-run ledger entries."""
    run_key: str
    claim_sha256: str
    reservation_id: str
    reserved_bytes: int


@dataclass(frozen=True)
class SharedTransferState:
    org_id: str = field(repr=False)
    project_id: str = field(repr=False)
    period_start: datetime
    period_end: datetime
    captured_at: datetime
    metadata_updated_at: datetime
    provider_used_floor: int
    external_outstanding_floor: int
    debits: tuple[SharedTransferDebit, ...]


@dataclass(frozen=True)
class SharedTransferProposal:
    state: SharedTransferState = field(repr=False)
    evidence_before_debit: TransferEvidence = field(repr=False)
    # A valid observation may durably advance the floor with no admission.
    debit: SharedTransferDebit | None = field(repr=False)


def _reservation_id(value):
    try:
        parsed = UUID(value)
        return type(value) is str and parsed.version == 4 and str(parsed) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _valid_shared_state(state, now):
    if type(state) is not SharedTransferState or not _utc(now):
        return False
    if not all(_identity(value) for value in (state.org_id, state.project_id)):
        return False
    if not all(_utc(value) for value in (
        state.period_start, state.period_end, state.captured_at, state.metadata_updated_at,
    )):
        return False
    if (state.period_start, state.period_end) != _month(now):
        return False
    if not state.period_start <= state.metadata_updated_at <= state.captured_at <= now < state.period_end:
        return False
    if not _bytes(state.provider_used_floor) or not _bytes(state.external_outstanding_floor):
        return False
    if type(state.debits) is not tuple or len(state.debits) > MAX_SHARED_DEBITS:
        return False
    if any(type(debit) is not SharedTransferDebit or not _hex(debit.run_key, 64)
           or not _hex(debit.claim_sha256, 64) or not _reservation_id(debit.reservation_id)
           or not _bytes(debit.reserved_bytes, positive=True) for debit in state.debits):
        return False
    return (
        len({debit.run_key for debit in state.debits}) == len(state.debits)
        and len({debit.reservation_id for debit in state.debits}) == len(state.debits)
        # A trustworthy over-cap observation must be representable without
        # granting another debit. Prior reservations themselves never
        # exceed the monthly ceiling, even if floors subsequently rise.
        and sum(debit.reserved_bytes for debit in state.debits) <= TRANSFER_CEILING_BYTES
    )


def propose_shared_transfer(state, evidence, claim, *, now, reservation_id):
    """Pure append-only transition, requiring the existing admission predicate.

    Entire local debit remains charged even after failed, cancelled, completed
    or uncertain runs. Provider/other-consumer floors are monotonic and all
    local debits additive (possible double count is intentionally conservative).
    No automatic new-month bootstrap or refunds; independently verified
    reconciliation of the prior period is a separate unsupplied authority.
    """
    try:
        if (not _valid_shared_state(state, now) or type(claim) is not SharedTransferClaim
                or type(evidence) is not TransferEvidence or not _reservation_id(reservation_id)
                or claim.repository_id != "1356268330" or claim.ref != "refs/heads/main"
                or type(claim.run_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", claim.run_id)
                or type(claim.run_attempt) is not int or claim.run_attempt != 1
                or not _hex(claim.head_sha, 40) or not _hex(claim.parameters_sha256, 64)
                or (claim.consumer, claim.workflow_path, claim.event_name, claim.operation) not in _SHARED_OPERATIONS
                or (claim.org_id, claim.project_id) != (state.org_id, state.project_id)
                or (claim.period_start, claim.period_end) != (state.period_start, state.period_end)
                or not _utc(claim.period_start) or not _utc(claim.period_end)
                or not _utc(claim.operation_deadline) or not _bytes(claim.operation_ceiling_bytes, positive=True)):
            return None
        # First validate *unmodified* fresh independent evidence. The
        # existing predicate's ceiling denial is still a trustworthy
        # observation: persist its monotonic high-water mark before stopping.
        # Other denials are malformed/stale/unknown and cannot update state.
        admission = {"expected_org_id": claim.org_id, "expected_project_id": claim.project_id,
                     "now": now, "operation_ceiling_bytes": claim.operation_ceiling_bytes,
                     "operation_deadline": claim.operation_deadline}
        decision = transfer_admission(evidence, **admission)
        if (decision not in {"eligible_for_reservation", "hold_transfer_ceiling"}
                or evidence.captured_at < state.captured_at or evidence.metadata_updated_at < state.metadata_updated_at):
            return None
        used = max(evidence.used_bytes, state.provider_used_floor)
        external = max(evidence.outstanding_bytes, state.external_outstanding_floor)
        observed = replace(state, captured_at=evidence.captured_at,
                           metadata_updated_at=evidence.metadata_updated_at, provider_used_floor=used,
                           external_outstanding_floor=external)
        if not _valid_shared_state(observed, now):
            return None
        adjusted = replace(evidence, used_bytes=used, outstanding_bytes=external + sum(
            item.reserved_bytes for item in state.debits
        ))
        # Deduplicate the whole original run across action aliases and
        # consumers. Even a denied valid claim can advance the observation
        # only (with no reservation); unchanged state needs no CAS.
        run_key = _sha([claim.repository_id, claim.run_id])
        if (decision != "eligible_for_reservation" or len(state.debits) >= MAX_SHARED_DEBITS
                or any(item.run_key == run_key or item.reservation_id == reservation_id for item in state.debits)
                or transfer_admission(adjusted, **admission) != "eligible_for_reservation"):
            return SharedTransferProposal(observed, adjusted, None) if observed != state else None
        debit = SharedTransferDebit(
            run_key, _sha([
                claim.repository_id, claim.workflow_path, claim.event_name, claim.ref, claim.run_id,
                claim.run_attempt, claim.head_sha, claim.consumer, claim.operation, claim.parameters_sha256,
                claim.org_id, claim.project_id, claim.period_start.isoformat(), claim.period_end.isoformat(),
                claim.operation_deadline.isoformat(), claim.operation_ceiling_bytes,
            ]), reservation_id, claim.operation_ceiling_bytes,
        )
        candidate = replace(observed, debits=(*state.debits, debit))
        if not _valid_shared_state(candidate, now):
            return None
        return SharedTransferProposal(candidate, adjusted, debit)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None
