"""Offline shared Neon reservation journal adapter.

No actual GitHub transport, ref, secret, meter issuer, or launcher is supplied.
A protected future runtime must independently pin the exact previous commit,
parent and ciphertext digest (including restore/other-consumer continuity).
A fake-only append/nonforce-CAS test cannot establish real repository ACLs
or a billed transfer limit.
"""

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.neon_transfer_budget import (
    SharedTransferClaim,
    SharedTransferDebit,
    SharedTransferProposal,
    SharedTransferState,
    TransferEvidence,
    _hex,
    _identity,
    _valid_shared_state,
    propose_shared_transfer,
)

MAX_JOURNAL_BYTES = 1024 * 1024
SOURCE_REPOSITORY_ID = "1356268330"
SOURCE_REPOSITORY = "NicoCipher/JobSift"
DEDICATED_REPOSITORY_ID = "1513611073"
DEDICATED_REPOSITORY = "NicoCipher/JobSift-quota-journal"
DEDICATED_REF = "refs/heads/jobsift-neon-transfer-ledger"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _digest(value):
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class JournalScope:
    repository_id: str
    repository_name: str
    ref: str
    org_id: str = field(repr=False)
    project_id: str = field(repr=False)


@dataclass(frozen=True)
class JournalRecord:
    head_sha: str
    parent_sha: str
    ciphertext: bytes = field(repr=False)


@dataclass(frozen=True)
class PinnedJournalPredecessor:
    """Independently obtained, never minted by reading a mutable ref here."""
    head_sha: str
    parent_sha: str
    ciphertext_sha256: str


@dataclass(frozen=True)
class ConsumedTransferClaim:
    proposal: SharedTransferProposal = field(repr=False)
    predecessor_checkpoint_sha256: str
    claimed_at: datetime


class JournalCAS(Protocol):
    """Injected fake interface only. No real implementation is provided.

    create_child must create one immutable child of the exact parent with
    exactly these bytes. advance_nonforce is atomic expected-head CAS; the
    future real adapter must also verify commit/tree/blob identities and
    protected no-force/no-delete continuity. Never retry an unknown result.
    """

    def authorize_claim(self, scope: JournalScope, pin: PinnedJournalPredecessor,
                        claim: SharedTransferClaim, now: datetime) -> bool: ...
    def read_head(self, scope: JournalScope) -> JournalRecord: ...
    def create_child(self, scope: JournalScope, parent: str, ciphertext: bytes) -> JournalRecord: ...
    def advance_nonforce(self, scope: JournalScope, expected: str, child: str) -> bool: ...


def _dedicated_scope(scope):
    return (
        type(scope) is JournalScope
        and (scope.repository_id, scope.repository_name, scope.ref)
        == (DEDICATED_REPOSITORY_ID, DEDICATED_REPOSITORY, DEDICATED_REF)
    )


def _scope_valid(scope):
    return (
        type(scope) is JournalScope
        and _identity(scope.org_id) and _identity(scope.project_id)
        and (
            _dedicated_scope(scope)
            or (
                scope.repository_id == SOURCE_REPOSITORY_ID
                and scope.repository_name == SOURCE_REPOSITORY
                and type(scope.ref) is str
                and re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9_-]{0,99}", scope.ref)
                and scope.ref != "refs/heads/main"
            )
        )
    )


def _source_claim_matches(scope, claim):
    # Work is authorized only for the source repository, never for a run
    # belonging to the ledger repository. The journal location is independent.
    return (
        _scope_valid(scope) and type(claim) is SharedTransferClaim
        and (claim.repository_id, claim.org_id, claim.project_id)
        == (SOURCE_REPOSITORY_ID, scope.org_id, scope.project_id)
    )


def _journal_key(scope, key):
    # A dedicated protected input key is required by the future issuer. Domain
    # separation also prevents accidental cryptographic reuse across ledgers.
    # Existing source-repository fixture ciphertext stays byte-compatible.
    if type(key) is not bytes or len(key) != 32 or not _scope_valid(scope):
        raise ValueError("transfer journal held")
    if _dedicated_scope(scope):
        return hmac.digest(key, b"jobsift-dedicated-neon-transfer-journal-v1", "sha256")
    return key


def _record_valid(record):
    return (
        type(record) is JournalRecord and _hex(record.head_sha, 40) and _hex(record.parent_sha, 40)
        and record.head_sha != record.parent_sha
        and type(record.ciphertext) is bytes and 28 < len(record.ciphertext) <= MAX_JOURNAL_BYTES
    )


def _pin_valid(pin):
    return (
        type(pin) is PinnedJournalPredecessor
        and _hex(pin.head_sha, 40) and _hex(pin.parent_sha, 40) and _hex(pin.ciphertext_sha256, 64)
        and pin.head_sha != pin.parent_sha
    )


def _aad(scope, parent):
    if not _scope_valid(scope) or not _hex(parent, 40):
        raise ValueError("transfer journal held")
    # Dedicated key and associated data; the same ciphertext cannot be moved
    # between account/project, repo/ref or its immutable parent.
    purpose = "jobsift-dedicated-neon-transfer-journal-v1" if _dedicated_scope(scope) else "jobsift-transfer-journal-v1"
    return _canonical([purpose, scope.repository_id, scope.repository_name,
                       scope.ref, scope.org_id, scope.project_id, parent])


def _state_payload(state):
    return {
        "org_id": state.org_id, "project_id": state.project_id,
        "period_start": state.period_start.isoformat(), "period_end": state.period_end.isoformat(),
        "captured_at": state.captured_at.isoformat(), "metadata_updated_at": state.metadata_updated_at.isoformat(),
        "provider_used_floor": state.provider_used_floor, "external_outstanding_floor": state.external_outstanding_floor,
        "debits": [[debit.run_key, debit.claim_sha256, debit.reservation_id, debit.reserved_bytes]
                   for debit in state.debits],
    }


def _encode_state(state, scope, parent, key, now):
    if (not _valid_shared_state(state, now) or type(key) is not bytes or len(key) != 32
            or (state.org_id, state.project_id) != (scope.org_id, scope.project_id)):
        raise ValueError("transfer journal held")
    plain = _canonical(_state_payload(state))
    if len(plain) + 28 > MAX_JOURNAL_BYTES:
        raise ValueError("transfer journal held")
    nonce = os.urandom(12)
    return nonce + AESGCM(_journal_key(scope, key)).encrypt(nonce, plain, _aad(scope, parent))


def _decode_state(record, scope, key, now):
    if not _record_valid(record) or type(key) is not bytes or len(key) != 32:
        raise ValueError("transfer journal held")
    sealed = record.ciphertext
    raw = AESGCM(_journal_key(scope, key)).decrypt(sealed[:12], sealed[12:], _aad(scope, record.parent_sha))
    data = json.loads(raw)
    # Reject duplicate/malformed/noncanonical JSON and unexpected fields.
    if (not isinstance(data, dict) or _canonical(data) != raw or set(data) != {
        "org_id", "project_id", "period_start", "period_end", "captured_at", "metadata_updated_at",
        "provider_used_floor", "external_outstanding_floor", "debits",
    } or type(data["debits"]) is not list
            or any(type(item) is not list or len(item) != 4 for item in data["debits"])):
        raise ValueError("transfer journal held")
    dates = {name: datetime.fromisoformat(data[name]) for name in (
        "period_start", "period_end", "captured_at", "metadata_updated_at",
    )}
    state = SharedTransferState(
        org_id=data["org_id"], project_id=data["project_id"],
        **dates, provider_used_floor=data["provider_used_floor"],
        external_outstanding_floor=data["external_outstanding_floor"],
        debits=tuple(SharedTransferDebit(*item) for item in data["debits"]),
    )
    if (not _valid_shared_state(state, now) or _state_payload(state) != data
            or (state.org_id, state.project_id) != (scope.org_id, scope.project_id)):
        raise ValueError("transfer journal held")
    return state


@dataclass(frozen=True)
class SharedTransferJournal:
    """One consumption against one independently pinned predecessor.

    No implicit bootstrap, settlement, ref retry, force update, or refund.
    If a competing writer advances after our CAS but before readback, we
    hold and retain our debit rather than infer ownership of the current tip.
    """
    scope: JournalScope = field(repr=False)
    key: bytes = field(repr=False)
    transport: JournalCAS = field(repr=False)

    def consume(self, *, pin: PinnedJournalPredecessor, claim: SharedTransferClaim,
                evidence: TransferEvidence, now: datetime) -> ConsumedTransferClaim | None:
        try:
            if (not _scope_valid(self.scope) or not _pin_valid(pin)
                    or type(self.key) is not bytes or len(self.key) != 32
                    or not _source_claim_matches(self.scope, claim)):
                return None
            # The supplied transport must independently establish the exact
            # writer/ref/runtime scope before any read or mutation.
            if self.transport.authorize_claim(self.scope, pin, claim, now) is not True:
                return None
            old = self.transport.read_head(self.scope)
            if (not _record_valid(old) or (old.head_sha, old.parent_sha, _digest(old.ciphertext))
                    != (pin.head_sha, pin.parent_sha, pin.ciphertext_sha256)):
                return None
            state = _decode_state(old, self.scope, self.key, now)
            proposal = propose_shared_transfer(state, evidence, claim, now=now, reservation_id=str(uuid4()))
            if proposal is None:
                return None
            sealed = _encode_state(proposal.state, self.scope, old.head_sha, self.key, now)
            child = self.transport.create_child(self.scope, old.head_sha, sealed)
            if (not _record_valid(child) or child.parent_sha != old.head_sha
                    or child.ciphertext != sealed):
                return None
            if self.transport.advance_nonforce(self.scope, old.head_sha, child.head_sha) is not True:
                return None
            confirmed = self.transport.read_head(self.scope)
            if not _record_valid(confirmed) or confirmed != child:
                return None
            # A valid observation may durably raise the month floor while
            # denying the claim. Return no permit, including on exact
            # successful readback of this observation-only child.
            if proposal.debit is None:
                return None
            checkpoint = _digest(_canonical([self.scope.repository_id, self.scope.ref,
                                            pin.head_sha, pin.parent_sha, pin.ciphertext_sha256]))
            return ConsumedTransferClaim(proposal, checkpoint, now)
        except Exception:  # noqa: BLE001 -- no raw errors, retry, refund or false authority.
            return None
