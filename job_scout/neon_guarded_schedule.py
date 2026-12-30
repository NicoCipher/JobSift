"""Isolated, pre-connection admission prototype for one scheduled preflight.

The real provider meter can lag and is not a hard transfer cap (see official
Neon consumption limits documentation). A future *protected* authority must
independently authenticate the exact GitHub run, project connection binding and
complete predecessor/other-consumer accounting, then atomically reserve and
consume this operation before returning a permit. No production authority or
repository factory is supplied here. A Python object, caller flag, or the pure
budget predicate alone is not a security boundary or actual authorization.
"""

import json
import os
import re
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from job_scout.neon_transfer_budget import (
    TRANSFER_CEILING_BYTES,
    SharedTransferClaim,
    TransferEvidence,
    transfer_admission,
)


@dataclass(frozen=True)
class ScheduleOperationEnvelope:
    """Independently pinned original run and complete proposed operation."""

    repository_id: str
    repository_name: str
    workflow_path: str
    event_name: str
    ref: str
    run_id: str
    run_attempt: int
    head_sha: str
    org_id: str = field(repr=False)
    project_id: str = field(repr=False)
    period_start: datetime
    period_end: datetime
    operation_deadline: datetime
    operation_ceiling_bytes: int
    operation: str
    max_lag_hours: int
    check_auto_proof_receipts: bool


@dataclass(frozen=True)
class ConsumedScheduleReservation:
    """Exact result of trusted atomic, one-use authority, never caller input.

    The predecessor checkpoint must bind complete chronological reconciliation,
    including outstanding reservations when earlier attempts failed, were
    canceled, had uncertain activity or could not be verified. A digest is
    merely a reference to externally authenticated proof; shape alone cannot
    establish its authenticity. The supplying authority owns that verification
    and durable uniqueness, including across processes, crashes and restores.
    """

    envelope: ScheduleOperationEnvelope = field(repr=False)
    evidence: TransferEvidence = field(repr=False)
    reservation_id: str = field(repr=False)
    predecessor_checkpoint_sha256: str = field(repr=False)
    claimed_at: datetime
    reserved_bytes: int
    state: str


@dataclass(frozen=True)
class GuardedScheduleLauncher:
    """Injected prospective operation launcher; not a real hosted capability.

    The intended trusted adapter establishes target/role and durable account
    reservation externally. This type is exercised with synthetic connectors
    only and is never created by the hosted environment or command line.
    """

    expected: ScheduleOperationEnvelope = field(repr=False)
    database_url: str = field(repr=False)
    clock: Callable = field(repr=False)
    consume_once: Callable = field(repr=False)
    controlled_connector_factory: Callable = field(repr=False)


class ScheduleAdmissionHeld(RuntimeError):
    """Fixed redacted result; never exposes account, secret or backend errors."""


def _hold():
    raise ScheduleAdmissionHeld("schedule transfer admission held") from None


def _utc(value):
    return type(value) is datetime and value.tzinfo is UTC


def _identity(value):
    return type(value) is str and bool(value) and value == value.strip()


def _digest(value):
    return (
        type(value) is str
        and re.fullmatch(r"[a-f0-9]{64}", value) is not None
        and value != "0" * 64
    )


def _uuid4(value):
    if type(value) is not str:
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _valid_envelope(value, now):
    if type(value) is not ScheduleOperationEnvelope or not _utc(now):
        return False
    if not all(
        _identity(item)
        for item in (
            value.repository_id,
            value.run_id,
            value.org_id,
            value.project_id,
            value.head_sha,
        )
    ):
        return False
    if not (
        re.fullmatch(r"[1-9][0-9]*", value.repository_id)
        and re.fullmatch(r"[1-9][0-9]*", value.run_id)
        and re.fullmatch(r"[a-f0-9]{40}", value.head_sha)
        and value.head_sha != "0" * 40
        and type(value.run_attempt) is int
        and value.run_attempt == 1
        and type(value.repository_name) is str
        and value.repository_name == "NicoCipher/JobSift"
        and type(value.workflow_path) is str
        and value.workflow_path == ".github/workflows/refresh-live-inventory.yml"
        and type(value.event_name) is str
        and value.event_name == "schedule"
        and type(value.ref) is str
        and value.ref == "refs/heads/main"
        and type(value.operation) is str
        and value.operation == "schedule-prepare"
        and type(value.operation_ceiling_bytes) is int
        and 0 < value.operation_ceiling_bytes <= TRANSFER_CEILING_BYTES
        and type(value.max_lag_hours) is int
        and value.max_lag_hours >= 1
        and type(value.check_auto_proof_receipts) is bool
        and all(
            _utc(item) for item in (value.period_start, value.period_end, value.operation_deadline)
        )
    ):
        return False
    try:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
    except (ValueError, OverflowError):
        return False
    return (value.period_start, value.period_end) == (
        start,
        end,
    ) and start <= now < value.operation_deadline < end


def shared_schedule_consumer(*, expected, journal, predecessor, evidence):
    """Adapt the shared durable *injected* journal to the existing callback.

    No real launcher or transport is supplied, no current ref is trusted as
    its own pin, and the exact schedule parameters remain in the claim.
    """
    from job_scout.neon_transfer_journal import SharedTransferJournal

    def consume_once(envelope, now):
        if (type(journal) is not SharedTransferJournal or type(envelope) is not ScheduleOperationEnvelope
                or envelope != expected or not _valid_envelope(expected, now)):
            return None
        claim = SharedTransferClaim(
            repository_id=expected.repository_id, workflow_path=expected.workflow_path,
            event_name=expected.event_name, ref=expected.ref, run_id=expected.run_id,
            run_attempt=expected.run_attempt, head_sha=expected.head_sha, consumer="automatic",
            operation=expected.operation, parameters_sha256=sha256(json.dumps(
                [expected.max_lag_hours, expected.check_auto_proof_receipts], separators=(",", ":")
            ).encode()).hexdigest(),
            org_id=expected.org_id, project_id=expected.project_id,
            period_start=expected.period_start, period_end=expected.period_end,
            operation_deadline=expected.operation_deadline, operation_ceiling_bytes=expected.operation_ceiling_bytes,
        )
        result = journal.consume(pin=predecessor, claim=claim, evidence=evidence, now=now)
        if result is None or result.proposal.debit is None:
            return None
        return ConsumedScheduleReservation(
            envelope, result.proposal.evidence_before_debit, result.proposal.debit.reservation_id,
            result.predecessor_checkpoint_sha256, result.claimed_at, result.proposal.debit.reserved_bytes, "consumed",
        )

    return consume_once


def consume_schedule_reservation(*, expected, clock, consume_once):
    """Exact existing preconnection checks, also used before supervised spawn."""
    try:
        before = clock()
        if (
            not _valid_envelope(expected, before)
            or not callable(consume_once)
        ):
            _hold()
        reservation = consume_once(expected, before)
        after = clock()
        if not _valid_envelope(expected, after) or not before <= after:
            _hold()
        if type(reservation) is not ConsumedScheduleReservation or not (
            type(reservation.envelope) is ScheduleOperationEnvelope
            and _valid_envelope(reservation.envelope, after)
            and reservation.envelope == expected
            and type(reservation.state) is str
            and reservation.state == "consumed"
            and _uuid4(reservation.reservation_id)
            and _digest(reservation.predecessor_checkpoint_sha256)
            and _utc(reservation.claimed_at)
            and before <= reservation.claimed_at <= after
            and type(reservation.reserved_bytes) is int
            and reservation.reserved_bytes == expected.operation_ceiling_bytes
            and type(reservation.evidence) is TransferEvidence
            and _utc(reservation.evidence.captured_at)
            and reservation.evidence.captured_at <= reservation.claimed_at
        ):
            _hold()
        if (
            transfer_admission(
                reservation.evidence,
                expected_org_id=expected.org_id,
                expected_project_id=expected.project_id,
                now=after,
                operation_ceiling_bytes=reservation.reserved_bytes,
                operation_deadline=expected.operation_deadline,
            )
            != "eligible_for_reservation"
        ):
            _hold()
    except Exception:  # noqa: BLE001 -- static fail-closed response for uncertain authority.
        _hold()
    return reservation, before, after


def guarded_schedule_prepare(
    *, expected, clock, consume_once, repository_factory, operation_context_factory=None,
):
    """Consume exact trusted authority *before* opening the existing repository.

    `expected` and `clock` come from the protected runtime, not untrusted
    workflow inputs; `consume_once(expected, now)` must atomically verify and
    debit the full scope exactly once. `repository_factory(expected)` must be
    independently bound to that project/connection, never an unverified URL.
    These are required injected boundaries, with no fallback. The caller may
    not substitute a true flag or a pure budget predicate for a reservation.
    Downstream errors never release the debit or retry a connect here.
    """
    # Resolve the existing local operation before sampling the deadline; its
    # import time must not sit between the final admission check and connect.
    from job_scout.inventory_refresh import prepare_scheduled_cohort
    from job_scout.storage.refresh_schedule import ScheduleRecoveryBlocked

    if not callable(repository_factory):
        _hold()
    reservation, _before, after = consume_schedule_reservation(
        expected=expected, clock=clock, consume_once=consume_once,
    )

    # The reservation is already consumed; never cancel or retry it even if
    # construction, schedule state, or delivery-proof inspection fails.
    try:
        context = (
            operation_context_factory(expected, reservation, after)
            if operation_context_factory is not None else nullcontext()
        )
        with context:
            repository = repository_factory(expected)
            return prepare_scheduled_cohort(
                repository=repository,
                now=after,
                max_lag_hours=expected.max_lag_hours,
                check_auto_proof_receipts=expected.check_auto_proof_receipts,
            )
    except ScheduleRecoveryBlocked:
        raise  # Existing safe typed schedule block and its authoritative counts.
    except Exception:  # noqa: BLE001 -- do not expose raw backend failure.
        raise ScheduleAdmissionHeld("reserved scheduler operation failed") from None



def guarded_schedule_cli_prepare(
    *, launcher, database_url, max_lag_hours, check_auto_proof_receipts, repository_factory,
):
    """Validate one CLI operation reservation before any repository factory/driver.

    Runtime account identity, target DSN and durable reservation must be
    independently authenticated by the supplied trusted launcher. No real
    launcher exists here. The guard cannot fall back to a legacy driver.
    """
    from job_scout.github_run_authority import _REPOSITORY_ID
    from job_scout.storage.postgres_connect import guarded_postgres_scope

    if (
        os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        or type(launcher) is not GuardedScheduleLauncher
        or type(launcher.expected) is not ScheduleOperationEnvelope
        or launcher.expected.repository_id != str(_REPOSITORY_ID)
        or type(database_url) is not str
        or not database_url.startswith(("postgresql://", "postgres://"))
        or type(launcher.database_url) is not str
        or launcher.database_url != database_url
        or database_url != database_url.strip()
        or type(max_lag_hours) is not int
        or type(check_auto_proof_receipts) is not bool
        or launcher.expected.max_lag_hours != max_lag_hours
        or launcher.expected.check_auto_proof_receipts is not check_auto_proof_receipts
        or not callable(launcher.controlled_connector_factory)
    ):
        _hold()

    @contextmanager
    def operation_context(expected, reservation, at):
        from psycopg.rows import dict_row

        # Construction of the independently bound controlled adapter happens
        # only after exact durable consumption. It must not connect on creation.
        controlled = launcher.controlled_connector_factory(expected, reservation)
        if not callable(controlled):
            _hold()
        latest = at

        def checked_clock():
            nonlocal latest
            now = launcher.clock()
            if not _valid_envelope(expected, now) or now < latest:
                _hold()
            latest = now
            return now

        def bounded_connector(*, site, database_url, **kwargs):
            checked_clock()
            # Schedule preparation reaches only the initialized repository.
            # A sibling operation or changed connection target cannot borrow
            # this authority. Recheck deadline/clock immediately before every
            # controlled connect, not just the repository constructor.
            if (
                type(site) is not str
                or site != "repository"
                or type(database_url) is not str
                or database_url != launcher.database_url
                or set(kwargs) != {"row_factory", "autocommit", "connect_timeout"}
                or kwargs["row_factory"] is not dict_row
                or kwargs["autocommit"] is not False
                or type(kwargs["connect_timeout"]) is not int
                or kwargs["connect_timeout"] != 5
            ):
                _hold()
            return controlled(site=site, database_url=database_url, **kwargs)

        # The concrete counted adapter owns its listener and relay lifetime.
        # Existing synthetic callback fixtures remain unchanged.
        from job_scout.neon_counted_connector import CountedPostgresConnector
        from job_scout.storage.countable_repository_session import (
            SequentialCountedRepositorySession,
        )

        if type(controlled) is CountedPostgresConnector:
            controlled.bind(expected, reservation, at)
            # Reuse the one metered physical connection across repository
            # transactions. Logical lease boundaries still retain the
            # original commits, rollback and checked deadline.
            with controlled, SequentialCountedRepositorySession(
                controlled_connector=bounded_connector,
                database_url=launcher.database_url,
                row_factory=dict_row,
                clock=checked_clock,
                deadline=expected.operation_deadline,
                max_leases=8,
            ):
                yield
            return
        with guarded_postgres_scope(bounded_connector):
            yield

    return guarded_schedule_prepare(
        expected=launcher.expected,
        clock=launcher.clock,
        consume_once=launcher.consume_once,
        repository_factory=repository_factory,
        operation_context_factory=operation_context,
    )
