"""Pure, default-unused monthly transfer admission contract.

An independently trusted future adapter must obtain the actual provider meter,
verify scope/account and all concurrent consumers, and atomically reconcile and
reserve the full operation envelope *before* any connection. A positive result
here is only eligibility for that reservation, never permission to connect,
run an operation, or claim a hard provider-side transfer guarantee. There is no
live constructor, credential, connection, or scheduler here.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

TRANSFER_LIMIT_BYTES = 5_000_000_000
TRANSFER_CEILING_BYTES = 4_700_000_000
TRANSFER_RESERVE_BYTES = TRANSFER_LIMIT_BYTES - TRANSFER_CEILING_BYTES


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
        evidence.used_bytes + evidence.outstanding_bytes + operation_ceiling_bytes
        > TRANSFER_CEILING_BYTES
    ):
        return "hold_transfer_ceiling"
    return "eligible_for_reservation"
