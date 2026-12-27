"""One prospective dedicated Neon journal genesis, never a transfer permit.

This code has no issuer, live transport, key loader, branch creator, or zero
fallback. The independently approved branch must point at an exact known README root
commit. All past and in-flight consumer liabilities must be reconciled into
the fresh provider observation and outstanding floor before this transition.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from job_scout.neon_transfer_budget import (
    SharedTransferState,
    TransferEvidence,
    _hex,
    _utc,
    _valid_shared_state,
    transfer_admission,
)
from job_scout.neon_transfer_journal import (
    JournalRecord,
    JournalScope,
    PinnedJournalPredecessor,
    _canonical,
    _decode_state,
    _dedicated_scope,
    _digest,
    _encode_state,
    _record_valid,
    _scope_valid,
)

# Exact existing public repository README root. The prospective protected
# ref must be independently pinned there; no arbitrary root or missing ref.
INITIAL_HEAD_SHA = "2ee1fb8f9150018aa813418949d4f97aa9dd9e19"
INITIAL_TREE_SHA = "e3bcecbd67a7c3b22651359deb7ae2047cc647ee"
INITIAL_BLOB_SHA = "263269be8653c353c1d8fe2c51a139838f07b3db"


@dataclass(frozen=True)
class PinnedGenesisHead:
    head_sha: str
    tree_sha: str

    @property
    def ciphertext(self):
        # This observed root has no encrypted state blob. Only the existing child writer uses
        # this marker to distinguish it from encrypted predecessor bytes.
        return b""


@dataclass(frozen=True)
class GenesisWitness:
    """Exact independent owner approval and reconciliation, not self-approval."""
    scope: JournalScope = field(repr=False)
    initial_head: PinnedGenesisHead = field(repr=False)
    approval_sha256: str = field(repr=False)
    evidence_sha256: str = field(repr=False)
    prior_reservations_reconciled: bool
    no_previous_neon_ledger_verified: bool
    all_consumers_paused_verified: bool
    outstanding_complete_verified: bool
    verified_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ConfirmedGenesis:
    """Readback pin only. This cannot open a connection or grant a debit."""
    predecessor: PinnedJournalPredecessor
    evidence_captured_at: datetime


class GenesisCAS(Protocol):
    def authorize_genesis(self, scope, pin, witness, now): ...
    def read_initial_head(self, scope) -> PinnedGenesisHead: ...
    def create_child(self, scope, parent, ciphertext) -> JournalRecord: ...
    def advance_nonforce(self, scope, expected, child) -> bool: ...
    def read_head(self, scope) -> JournalRecord: ...


def _genesis_pin_valid(pin):
    return type(pin) is PinnedGenesisHead and pin.head_sha == INITIAL_HEAD_SHA and pin.tree_sha == INITIAL_TREE_SHA


def genesis_evidence_digest(evidence):
    """Canonical private evidence identity; never expose underlying fields."""
    if type(evidence) is not TransferEvidence:
        raise ValueError("transfer genesis held")
    data = asdict(evidence)
    for name in ("period_start", "period_end", "captured_at", "metadata_updated_at"):
        if not _utc(data[name]):
            raise ValueError("transfer genesis held")
        data[name] = data[name].isoformat()
    return _digest(_canonical(data))


def _witness_valid(scope, pin, witness, now):
    return (
        _scope_valid(scope) and _dedicated_scope(scope) and _genesis_pin_valid(pin)
        and type(witness) is GenesisWitness
        and witness.scope == scope and witness.initial_head == pin
        and _hex(witness.approval_sha256, 64) and _hex(witness.evidence_sha256, 64)
        and all(value is True for value in (
            witness.prior_reservations_reconciled, witness.no_previous_neon_ledger_verified,
            witness.all_consumers_paused_verified, witness.outstanding_complete_verified,
        ))
        and _utc(now) and _utc(witness.verified_at) and _utc(witness.expires_at)
        and witness.verified_at <= now < witness.expires_at <= witness.verified_at + timedelta(minutes=5)
    )


def _initial_state(scope, pin, witness, evidence, now):
    if not _witness_valid(scope, pin, witness, now):
        raise ValueError("transfer genesis held")
    # The existing exact eligibility predicate validates the observation even
    # if the ceiling already denies more transfer. No operation is reserved.
    decision = transfer_admission(
        evidence, expected_org_id=scope.org_id, expected_project_id=scope.project_id,
        now=now, operation_ceiling_bytes=1, operation_deadline=now + timedelta(seconds=1),
    )
    if (decision not in {"eligible_for_reservation", "hold_transfer_ceiling"}
            or genesis_evidence_digest(evidence) != witness.evidence_sha256
            or evidence.captured_at > witness.verified_at):
        raise ValueError("transfer genesis held")
    state = SharedTransferState(
        scope.org_id, scope.project_id, evidence.period_start, evidence.period_end,
        evidence.captured_at, evidence.metadata_updated_at,
        evidence.used_bytes, evidence.outstanding_bytes, (),
    )
    if not _valid_shared_state(state, now):
        raise ValueError("transfer genesis held")
    return state


@dataclass(frozen=True)
class NeonTransferGenesis:
    """Compare-and-advance an exact previously approved README root once."""
    scope: JournalScope = field(repr=False)
    key: bytes = field(repr=False)
    transport: GenesisCAS = field(repr=False)

    def initialize(self, *, pin, witness, evidence, now):
        try:
            state = _initial_state(self.scope, pin, witness, evidence, now)
            if type(self.key) is not bytes or len(self.key) != 32:
                return None
            if self.transport.authorize_genesis(self.scope, pin, witness, now) is not True:
                return None
            if self.transport.read_initial_head(self.scope) != pin:
                return None
            sealed = _encode_state(state, self.scope, pin.head_sha, self.key, now)
            child = self.transport.create_child(self.scope, pin.head_sha, sealed)
            if not _record_valid(child) or child.parent_sha != pin.head_sha or child.ciphertext != sealed:
                return None
            if self.transport.advance_nonforce(self.scope, pin.head_sha, child.head_sha) is not True:
                return None
            confirmed = self.transport.read_head(self.scope)
            if confirmed != child or _decode_state(confirmed, self.scope, self.key, now) != state:
                return None
            return ConfirmedGenesis(
                PinnedJournalPredecessor(confirmed.head_sha, confirmed.parent_sha, _digest(confirmed.ciphertext)),
                evidence.captured_at,
            )
        except Exception:  # noqa: BLE001 -- no raw details, retry or inferred genesis.
            return None
