"""Fixed isolated-quota journal coordinator.

The existing slot accounting is unchanged. An independently authenticated
transport and predecessor are mandatory; no real runtime issuer, token loader,
genesis writer, provider request or repository configuration is supplied here.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Protocol

from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_counter_snapshot import (
    MAX_COUNTER_CHECKPOINT_BYTES,
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import ProviderFloor, QuotaDenial, Reservation, _decode
from job_scout.storage.shared_index_slot_checkpoint import (
    PlannedQuotaAttempt,
    SlotChargeProposal,
    SlotQuotaPlan,
    _scope,
    propose_continuity_bootstrap_charge,
    propose_daily_bootstrap_charge,
    propose_daily_bootstrap_settlement,
    propose_pegel_cooldown,
    propose_slot_charge,
    propose_slot_settlement,
)

REPOSITORY_ID = "1513611073"
REPOSITORY_NAME = "NicoCipher/JobSift-quota-journal"
JOURNAL_REF = "refs/heads/jobsift-index-quota-ledger"
INITIAL_README_HEAD = "2ee1fb8f9150018aa813418949d4f97aa9dd9e19"


class IndexJournalHeld(RuntimeError):
    """Static failure; never contains credentials or checkpoint contents."""


@dataclass(frozen=True)
class IndexCheckpointRecord:
    head: str
    parent: str
    ciphertext: bytes = field(repr=False)


@dataclass(frozen=True)
class IndexCheckpointPin:
    """Independent trusted predecessor, not inferred by the coordinator."""
    head: str
    parent: str
    ciphertext_sha256: str


class IndexJournalTransport(Protocol):
    """Fixed repository and branch; future protected implementation only."""

    def authorize_checkpoint(self, pin: IndexCheckpointPin, *, operation: str) -> bool: ...
    def read_checkpoint(self) -> IndexCheckpointRecord: ...
    def create_checkpoint(self, parent: str, ciphertext: bytes) -> IndexCheckpointRecord: ...
    def advance_nonforce(self, parent: str, child: str) -> bool: ...


@dataclass(frozen=True)
class ConfirmedQuotaCharge:
    checkpoint_head: str
    reservations: tuple[Reservation, ...] = field(repr=False)
    denial: QuotaDenial | None
    # Committed accounting does not itself authorize the planned HTTP calls.
    admission_authority: bool = False


@dataclass(frozen=True)
class ConfirmedQuotaSettlement:
    checkpoint_head: str
    settled_count: int
    held_count: int
    admission_authority: bool = False


@dataclass(frozen=True)
class ConfirmedQuotaCooldown:
    checkpoint_head: str
    admission_authority: bool = False


@dataclass(frozen=True,repr=False)
class VerifiedFreeOnlyLedgerObservation:
    """Read-only authenticated current-day quota facts; no source authority."""
    checkpoint_head: str
    floor: ProviderFloor
    conservative_records: int
    observed_at: datetime
    admission_authority: bool = False


@dataclass(frozen=True)
class ConfirmedCounterMigration:
    checkpoint_head: str
    admission_authority: bool = False


def _sha(value, length):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None and value != "0" * length


def _record_ok(record):
    return (type(record) is IndexCheckpointRecord and _sha(record.head, 40)
            and _sha(record.parent, 40) and record.head != record.parent
            and type(record.ciphertext) is bytes
            and 28 < len(record.ciphertext) <= MAX_COUNTER_CHECKPOINT_BYTES + 28)


def _headcount_v3_plan(admission, now):
    """Existing hosted HCL operation authority stays HCL-only after migration."""
    from job_scout.storage.shared_index_v3_slot_checkpoint import V3SlotAdmission, _authorize
    from job_scout.storage.shared_quota_v2_preview import ProposedSource

    if type(admission) is not V3SlotAdmission:
        raise ValueError("V3 Headcount scope held")
    plan = SlotQuotaPlan(admission.original_hour, (PlannedQuotaAttempt("headcountlabs", 50),))
    _authorize(plan, admission, now)
    if len(admission.source_grants) != 1 or admission.source_grants[0][0] is not ProposedSource.HEADCOUNT:
        raise ValueError("V3 Headcount scope held")
    return plan


def _checkpoint_aggregate(checkpoint):
    rows = decode_counter_checkpoint(checkpoint)
    state = _decode(next(row.crawl_id for row in rows if row.query_id == "__state__"), 1024)
    marker = next((_decode(row.crawl_id, 1024) for row in rows if row.query_id == "__bootstrap__"), None)
    return state, marker


def _ready_free_only_floor(before, *, head, now):
    """Decode already authenticated bytes; no authority or remote operation."""
    from job_scout.headcountlabs import MONTHLY_RECORD_CAP
    from job_scout.storage.shared_index_quota import _records, _validate_state
    from job_scout.storage.shared_quota_v2_preview import validate_proposed_v2_aggregate

    state,marker=_checkpoint_aggregate(before)
    if state["version"]==1:
        _validate_state(state)
        prefixes=("hcl","pegel")
    elif state["version"]==2:
        validate_proposed_v2_aggregate(state)
        prefixes=("hcl","pegel","yub")
    else:
        raise IndexJournalHeld("index quota checkpoint held")
    if (type(now) is not datetime or now.tzinfo is not UTC or state["day"]!=now.date().isoformat()
            or state["month"]!=now.strftime("%Y-%m")
            or datetime.fromisoformat(state["last_at"])>now or not marker
            or marker["day"]!=state["day"] or marker["ready"] is not True
            or state["halted"] or state["pending_attempts"] or state["day_pending_attempts"]):
        raise IndexJournalHeld("index quota checkpoint held")
    total=_records(state,prefixes)
    if type(total) is not int or not 0<=total<=MONTHLY_RECORD_CAP:
        raise IndexJournalHeld("index quota checkpoint held")
    floor=ProviderFloor(state["day"],state["month"],state["provider_records"],state["provider_requests"])
    return VerifiedFreeOnlyLedgerObservation(head,floor,total,now)


@dataclass(frozen=True,repr=False)
class VerifiedPriorDayLedgerObservation:
    """Authenticated reconciled same-month prior day, not bootstrap authority."""
    checkpoint_head: str
    day: str
    month: str
    observed_at: datetime
    admission_authority: bool = False


def _ready_or_prior_day_floor(before, *, head, now):
    """Distinguish exact prior-day readiness from all other holds, never rollover months."""
    from job_scout.storage.shared_index_quota import _validate_state
    from job_scout.storage.shared_quota_v2_preview import validate_proposed_v2_aggregate
    state,marker=_checkpoint_aggregate(before)
    if state['day']==now.date().isoformat():
        return _ready_free_only_floor(before,head=head,now=now)
    if state['version']==1:
        _validate_state(state)
    elif state['version']==2:
        validate_proposed_v2_aggregate(state)
    else:
        raise IndexJournalHeld('index quota checkpoint held')
    if (type(now) is not datetime or now.tzinfo is not UTC or state['day']>=now.date().isoformat()
            or state['month']!=now.strftime('%Y-%m') or datetime.fromisoformat(state['last_at'])>now
            or not marker or marker['day']!=state['day'] or marker['ready'] is not True
            or state['halted'] or state['pending_attempts'] or state['day_pending_attempts']
            or any(value for name,value in state.items() if name.endswith('_pending'))):
        raise IndexJournalHeld('index quota checkpoint held')
    return VerifiedPriorDayLedgerObservation(head,state['day'],state['month'],now)


class IndexQuotaJournal:
    """One immutable predecessor transition; no replay or automatic retries."""

    def __init__(self, transport: IndexJournalTransport):
        self._transport = transport
        self._used = False
        self._lock = Lock()

    def _begin(self, pin, key, operation):
        with self._lock:
            if self._used:
                raise IndexJournalHeld("index quota checkpoint held")
            self._used = True
        if (type(pin) is not IndexCheckpointPin or not _sha(pin.head, 40)
                or not _sha(pin.parent, 40) or pin.head == pin.parent
                or pin.head == INITIAL_README_HEAD or not _sha(pin.ciphertext_sha256, 64)
                or type(key) is not bytes or len(key) != 32
                or self._transport.authorize_checkpoint(pin, operation=operation) is not True):
            raise IndexJournalHeld("index quota checkpoint held")
        record = self._transport.read_checkpoint()
        if (not _record_ok(record) or (record.head, record.parent) != (pin.head, pin.parent)
                or not hmac.compare_digest(hashlib.sha256(record.ciphertext).hexdigest(),
                                           pin.ciphertext_sha256)):
            raise IndexJournalHeld("index quota checkpoint held")
        rows = open_counter_checkpoint(record.ciphertext, key=key,
                                       repository_id=REPOSITORY_ID, ref=JOURNAL_REF, parent=record.parent)
        return record, encode_counter_checkpoint(rows)

    def _commit(self, predecessor, before, successor, key):
        if before == successor:
            # No live requests are authorized by an unchanged checkpoint.
            return predecessor.head
        encrypted = seal_counter_checkpoint(decode_counter_checkpoint(successor), key=key,
                                            repository_id=REPOSITORY_ID, ref=JOURNAL_REF,
                                            parent=predecessor.head)
        child = self._transport.create_checkpoint(predecessor.head, encrypted)
        if (not _record_ok(child) or child.parent != predecessor.head
                or child.head in {predecessor.head, INITIAL_README_HEAD}
                or child.ciphertext != encrypted):
            raise IndexJournalHeld("index quota checkpoint held")
        if self._transport.advance_nonforce(predecessor.head, child.head) is not True:
            raise IndexJournalHeld("index quota checkpoint held")
        confirmed = self._transport.read_checkpoint()
        if not _record_ok(confirmed) or confirmed != child:
            raise IndexJournalHeld("index quota checkpoint held")
        return child.head

    def charge(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan, *,
               key: bytes, now: datetime, floor: ProviderFloor) -> ConfirmedQuotaCharge:
        try:
            record, before = self._begin(pin, key, "charge")
            proposal = propose_slot_charge(before, plan, now=now, floor=floor)
            if proposal.reservations and proposal.checkpoint == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCharge(head, proposal.reservations, proposal.denial)
        except Exception:  # noqa: BLE001 -- ambiguous commit holds, no raw error.
            # Do not issue any receipt on an ambiguous update/readback. Any
            # durable charge remains reserved at the authoritative writer.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def charge_first_headcount(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan, *,
                               key: bytes, now: datetime) -> tuple[ConfirmedQuotaCharge, ProviderFloor]:
        """Import only the current-day authenticated staged genesis floor.

        No mutable ref read establishes its own pin. This one-time operation
        requires the independently authenticated exact genesis predecessor; a
        successor is not accepted as a fresh genesis or a replay opportunity.
        """
        try:
            record, before = self._begin(pin,key,"charge")
            if (record.parent != INITIAL_README_HEAD or type(now) is not datetime or now.tzinfo is not UTC
                    or type(plan) is not SlotQuotaPlan or len(plan.attempts) != 1
                    or plan.attempts[0].source != "headcountlabs"):
                raise IndexJournalHeld("index quota checkpoint held")
            state=_decode(next(row.crawl_id for row in decode_counter_checkpoint(before) if row.query_id=="__state__"),1024)
            if (state["day"] != now.date().isoformat() or state["month"] != now.strftime("%Y-%m")
                    or state["halted"] or state["pending_attempts"] != 0 or state["hcl_confirmed"] != 0
                    or state["hcl_requests"] != 1 or state["pegel_confirmed"] != 0 or state["pegel_requests"] != 0):
                raise IndexJournalHeld("index quota checkpoint held")
            floor=ProviderFloor(state["day"],state["month"],state["provider_records"],state["provider_requests"])
            proposal=propose_slot_charge(before,plan,now=now,floor=floor)
            if proposal.reservations and proposal.checkpoint==before:
                raise IndexJournalHeld("index quota checkpoint held")
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaCharge(head,proposal.reservations,proposal.denial),floor
        except Exception:  # noqa: BLE001 -- ambiguous or stale genesis holds without egress.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def observe_current_free_only_floor(self, pin: IndexCheckpointPin, *, key: bytes, now: datetime) -> VerifiedFreeOnlyLedgerObservation:
        """Use the existing authenticated charge-read boundary, without a write.

        This does not prove external account continuity or paid-off settings.
        A future trusted host must separately establish those facts and still
        charge the exact same authenticated predecessor through the writer.
        """
        try:
            record,before=self._begin(pin,key,"charge")
            return _ready_free_only_floor(before,head=record.head,now=now)
        except Exception:  # noqa: BLE001 -- no private quota or checkpoint bytes exposed.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def charge_recurring_headcount(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan, *, key: bytes,
                                   now: datetime, standing_account_scope_verified: bool, v3_admission=None,
                                   standing_free_only_policy=None):
        """Read a same-day authenticated stored floor; no separate analytics GET hourly."""
        try:
            record, before = self._begin(pin, key, "charge")
            if (standing_account_scope_verified is not True or type(now) is not datetime or now.tzinfo is not UTC
                    or type(plan) is not SlotQuotaPlan or len(plan.attempts) != 1
                    or plan.attempts[0].source != "headcountlabs"):
                raise IndexJournalHeld("index quota checkpoint held")
            if standing_free_only_policy is not None:
                from job_scout.headcount_standing_free_only_policy import (
                    VerifiedStandingFreeOnlyPolicy,
                )
                from job_scout.headcountlabs import MONTHLY_RECORD_CAP

                cost=standing_free_only_policy
                if (type(cost) is not VerifiedStandingFreeOnlyPolicy or not _sha(cost.policy_sha256,64)
                        or cost.current_checkpoint_head!=pin.head or cost.current_checkpoint_head!=record.head
                        or type(cost.expires_at) is not datetime or cost.expires_at.tzinfo is not UTC
                        or not now<cost.expires_at or cost.monthly_record_ceiling!=MONTHLY_RECORD_CAP
                        or type(cost.planned_records) is not int or cost.planned_records!=plan.attempts[0].maximum_records):
                    raise IndexJournalHeld("index quota checkpoint held")
            state, marker = _checkpoint_aggregate(before)
            if (state["day"] != now.date().isoformat() or state["month"] != now.strftime("%Y-%m")
                    or not marker or marker["day"] != state["day"] or marker["ready"] is not True):
                raise IndexJournalHeld("index quota checkpoint held")
            floor = ProviderFloor(state["day"], state["month"], state["provider_records"], state["provider_requests"])
            if standing_free_only_policy is not None:
                from job_scout.storage.shared_index_quota import _records

                prefixes = ("hcl","pegel","yub") if state["version"]==2 else ("hcl","pegel")
                if (standing_free_only_policy.floor!=floor
                        or type(standing_free_only_policy.conservative_records) is not int
                        or standing_free_only_policy.conservative_records!=_records(state,prefixes)
                        or state["pending_attempts"] or state["day_pending_attempts"]):
                    raise IndexJournalHeld("index quota checkpoint held")
            if state["version"] == 2:
                from job_scout.storage.shared_index_v3_slot_checkpoint import propose_v3_slot_charge
                if plan != _headcount_v3_plan(v3_admission, now):
                    raise IndexJournalHeld("index quota checkpoint held")
                proposal = propose_v3_slot_charge(before, plan, now=now, floor=floor, admission=v3_admission)
            else:
                if state["pegel_pending"] or state["pegel_confirmed"] or state["pegel_requests"]:
                    raise IndexJournalHeld("index quota checkpoint held")
                proposal = propose_slot_charge(before, plan, now=now, floor=floor)
            if proposal.reservations and proposal.checkpoint == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCharge(head, proposal.reservations, proposal.denial), floor
        except Exception:  # noqa: BLE001 -- no authority on an unknown or stale state.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def continuity_bootstrap_charge(self, pin: IndexCheckpointPin, *, key: bytes, now: datetime,
                                    standing_account_scope_verified: bool, v3_admission=None, migration_only=False) -> ConfirmedQuotaCharge:
        """One durable zero-record analytics reservation from real prior continuity."""
        try:
            record, before = self._begin(pin, key, "bootstrap_charge")
            state, marker = _checkpoint_aggregate(before)
            if type(migration_only) is not bool:
                raise IndexJournalHeld("index quota checkpoint held")
            if migration_only:
                # The one January migration can only start before today's
                # bootstrap from a reconciled legacy predecessor.
                if (standing_account_scope_verified is not True
                        or type(now) is not datetime or now.tzinfo is not UTC
                        or now.date().isoformat() != "2027-01-01"
                        or state["version"] != 1 or state["halted"] is not False
                        or state["day"] >= now.date().isoformat()
                        or any(state[name] for name in ("pending_attempts", "day_pending_attempts",
                            "hcl_pending", "pegel_pending"))
                        or marker is not None and marker["day"] == now.date().isoformat()):
                    raise IndexJournalHeld("index quota checkpoint held")
                _headcount_v3_plan(v3_admission, now)
            if state["version"] == 2:
                from job_scout.storage.shared_index_v3_slot_checkpoint import (
                    propose_v3_bootstrap_charge,
                )
                if standing_account_scope_verified is not True:
                    raise IndexJournalHeld("index quota checkpoint held")
                _headcount_v3_plan(v3_admission, now)
                if marker is not None and marker["day"] == now.date().isoformat():
                    proposal = SlotChargeProposal(
                        before, (), QuotaDenial.REPLAY_OR_ORDER if marker["ready"] else QuotaDenial.BOOTSTRAP_HELD)
                else:
                    proposal = propose_v3_bootstrap_charge(before, now=now, floor=None, standing_scope_verified=True)
            else:
                proposal = propose_continuity_bootstrap_charge(before, now=now,
                                standing_account_scope_verified=standing_account_scope_verified)
            if proposal.reservations and proposal.checkpoint == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCharge(head, proposal.reservations, proposal.denial)
        except Exception:  # noqa: BLE001 -- never issue a receipt on ambiguous commit.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def settle(self, pin: IndexCheckpointPin, receipts: tuple[tuple[Reservation, int], ...], *,
               key: bytes, now: datetime, floor: ProviderFloor, v3_admission=None) -> ConfirmedQuotaSettlement:
        try:
            record, before = self._begin(pin, key, "settle")
            state, _ = _checkpoint_aggregate(before)
            if state["version"] == 2:
                from job_scout.storage.shared_index_v3_slot_checkpoint import (
                    propose_v3_slot_settlement,
                )
                plan = _headcount_v3_plan(v3_admission, now)
                if (type(receipts) is not tuple or len(receipts) != 1 or type(receipts[0]) is not tuple
                        or len(receipts[0]) != 2 or type(receipts[0][0]) is not Reservation
                        or receipts[0][0].source != "headcountlabs" or receipts[0][0].ordinal != 0
                        or receipts[0][0].max_records != 50 or receipts[0][0].scope != _scope(plan, now, allow_yub=True)):
                    raise IndexJournalHeld("index quota checkpoint held")
                proposal = propose_v3_slot_settlement(before, receipts, now=now, floor=floor)
            else:
                proposal = propose_slot_settlement(before, receipts, now=now, floor=floor)
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaSettlement(head, proposal.settled_count, proposal.held_count)
        except Exception:  # noqa: BLE001 -- ambiguous commit holds, no raw error.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def hold_pegel_rate_limit(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan,
                              reservation: Reservation, *, key: bytes, now: datetime,
                              retry_after_seconds: int) -> ConfirmedQuotaCooldown:
        """Commit only an independently authorized exact 429 hold; no debit release.

        Existing hosted operation authorities intentionally do not recognize
        `pegel_cooldown` yet. Enabling that distinct scope requires future
        authenticated transport and compatible reader rollout.
        """
        try:
            record, before = self._begin(pin, key, "pegel_cooldown")
            proposal = propose_pegel_cooldown(before, plan, reservation, now=now,
                                              retry_after_seconds=retry_after_seconds)
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCooldown(head)
        except Exception:  # noqa: BLE001 -- ambiguous hold never grants egress.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def bootstrap_charge(self, pin: IndexCheckpointPin, *, key: bytes,
                         now: datetime, floor: ProviderFloor) -> ConfirmedQuotaCharge:
        try:
            record, before = self._begin(pin, key, "bootstrap_charge")
            proposal = propose_daily_bootstrap_charge(before, now=now, floor=floor)
            if proposal.reservations and proposal.checkpoint == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCharge(head, proposal.reservations, proposal.denial)
        except Exception:  # noqa: BLE001 -- ambiguous commit holds, no raw error.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def bootstrap_settle(self, pin: IndexCheckpointPin, reservation: Reservation, *,
                         key: bytes, actual_records: int, now: datetime,
                         floor: ProviderFloor, v3_admission=None) -> ConfirmedQuotaSettlement:
        try:
            record, before = self._begin(pin, key, "bootstrap_settle")
            state, _ = _checkpoint_aggregate(before)
            if state["version"] == 2:
                from job_scout.storage.shared_index_v3_slot_checkpoint import (
                    propose_v3_bootstrap_settlement,
                )
                _headcount_v3_plan(v3_admission, now)
                proposal = propose_v3_bootstrap_settlement(before, reservation, actual_records=actual_records,
                                                            now=now, floor=floor)
            else:
                proposal = propose_daily_bootstrap_settlement(before, reservation, actual_records=actual_records,
                                                              now=now, floor=floor)
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaSettlement(head, proposal.settled_count, proposal.held_count)
        except Exception:  # noqa: BLE001 -- ambiguous commit holds, no raw error.
            raise IndexJournalHeld("index quota checkpoint held") from None


    def migrate_after_reset(self, pin: IndexCheckpointPin, *, key: bytes, now: datetime, witness) -> ConfirmedCounterMigration:
        """One exact new-month CAS; ordinary hosted source authority remains excluded."""
        try:
            from job_scout.storage.shared_index_github_hosted import IndexGitHubHostedTransport
            from job_scout.storage.shared_index_reset_migration import (
                propose_post_reset_v3_migration,
            )

            record, before = self._begin(pin, key, "migrate_v2_after_reset")
            if (type(self._transport) is IndexGitHubHostedTransport
                    and self._transport.validate_reset_migration_witness(witness) is not True):
                raise IndexJournalHeld("index quota checkpoint held")
            successor = propose_post_reset_v3_migration(before, now=now, witness=witness, predecessor=pin)
            if successor == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, successor, key)
            return ConfirmedCounterMigration(head)
        except Exception:  # noqa: BLE001 -- ambiguous migration cannot issue authority or retry.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def charge_v3(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan, *, key: bytes,
                  now: datetime, floor: ProviderFloor, admission) -> ConfirmedQuotaCharge:
        """Distinct operation; no existing hosted writer grants it."""
        try:
            from job_scout.storage.shared_index_github_fixture import (
                IndexGitHubJournalFixtureTransport,
            )
            from job_scout.storage.shared_index_v3_slot_checkpoint import propose_v3_slot_charge

            # A bound Git fixture only rehearses authenticated recurring floor
            # derivation. Caller-provided floors remain the pure algebra seam.
            if type(self._transport) is IndexGitHubJournalFixtureTransport:
                raise IndexJournalHeld("index quota checkpoint held")
            record,before=self._begin(pin,key,"v3_charge")
            proposal=propose_v3_slot_charge(before,plan,now=now,floor=floor,admission=admission)
            if proposal.reservations and proposal.checkpoint==before:
                raise IndexJournalHeld("index quota checkpoint held")
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaCharge(head,proposal.reservations,proposal.denial)
        except Exception:  # noqa: BLE001 -- no ambiguous charge or retry.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def charge_recurring_v3_plan(self, pin: IndexCheckpointPin, plan: SlotQuotaPlan, *, key: bytes,
                                 now: datetime, admission) -> tuple[ConfirmedQuotaCharge, ProviderFloor]:
        """Use the authenticated current daily floor for one precharged V3 plan.

        All admitted sources share the original-hour plan and CAS. This method
        does not issue source grants or expand the hosted writer allowlist.
        """
        try:
            from job_scout.storage.shared_index_github_fixture import (
                IndexGitHubJournalFixtureTransport,
            )
            from job_scout.storage.shared_index_v3_slot_checkpoint import propose_v3_slot_charge

            record, before = self._begin(pin, key, "v3_charge")
            if type(self._transport) is IndexGitHubJournalFixtureTransport:
                self._transport.validate_v3_payload("v3_charge",now=now,checkpoint=before,plan=plan,admission=admission)
            state, marker = _checkpoint_aggregate(before)
            if (type(now) is not datetime or now.tzinfo is not UTC or type(plan) is not SlotQuotaPlan
                    or state["version"] != 2 or state["day"] != now.date().isoformat()
                    or state["month"] != now.strftime("%Y-%m") or not marker
                    or marker["day"] != state["day"] or marker["ready"] is not True):
                raise IndexJournalHeld("index quota checkpoint held")
            floor = ProviderFloor(state["day"], state["month"], state["provider_records"], state["provider_requests"])
            proposal = propose_v3_slot_charge(before, plan, now=now, floor=floor, admission=admission)
            if proposal.reservations and proposal.checkpoint == before:
                raise IndexJournalHeld("index quota checkpoint held")
            head = self._commit(record, before, proposal.checkpoint, key)
            return ConfirmedQuotaCharge(head, proposal.reservations, proposal.denial), floor
        except Exception:  # noqa: BLE001 -- no source authority or retry from an unknown checkpoint.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def settle_v3(self, pin: IndexCheckpointPin, receipts, *, key: bytes,
                  now: datetime, floor: ProviderFloor) -> ConfirmedQuotaSettlement:
        try:
            from job_scout.storage.shared_index_github_fixture import (
                IndexGitHubJournalFixtureTransport,
            )
            from job_scout.storage.shared_index_v3_slot_checkpoint import propose_v3_slot_settlement

            record,before=self._begin(pin,key,"v3_settle")
            if type(self._transport) is IndexGitHubJournalFixtureTransport:
                self._transport.validate_v3_payload("v3_settle",now=now,checkpoint=before,receipts=receipts,floor=floor)
            proposal=propose_v3_slot_settlement(before,receipts,now=now,floor=floor)
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaSettlement(head,proposal.settled_count,proposal.held_count)
        except Exception:  # noqa: BLE001 -- exact authenticated receipt only.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def bootstrap_charge_v3(self, pin: IndexCheckpointPin, *, key: bytes, now: datetime,
                            floor: ProviderFloor|None, standing_scope_verified: bool) -> ConfirmedQuotaCharge:
        try:
            from job_scout.storage.shared_index_v3_slot_checkpoint import (
                propose_v3_bootstrap_charge,
            )
            record,before=self._begin(pin,key,"v3_bootstrap_charge")
            proposal=propose_v3_bootstrap_charge(before,now=now,floor=floor,standing_scope_verified=standing_scope_verified)
            if proposal.reservations and proposal.checkpoint==before:
                raise IndexJournalHeld("index quota checkpoint held")
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaCharge(head,proposal.reservations,proposal.denial)
        except Exception:  # noqa: BLE001 -- no ambiguous receipt.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def bootstrap_settle_v3(self,pin:IndexCheckpointPin,reservation:Reservation,*,key:bytes,now:datetime,
                            actual_records:int,floor:ProviderFloor)->ConfirmedQuotaSettlement:
        try:
            from job_scout.storage.shared_index_v3_slot_checkpoint import (
                propose_v3_bootstrap_settlement,
            )
            record,before=self._begin(pin,key,"v3_bootstrap_settle")
            proposal=propose_v3_bootstrap_settlement(before,reservation,actual_records=actual_records,now=now,floor=floor)
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaSettlement(head,proposal.settled_count,proposal.held_count)
        except Exception:  # noqa: BLE001 -- no ambiguous receipt.
            raise IndexJournalHeld("index quota checkpoint held") from None

    def source_cooldown_v3(self,pin:IndexCheckpointPin,plan:SlotQuotaPlan,reservation:Reservation,*,key:bytes,
                           now:datetime,observed_at:datetime,retry_after_seconds:int,admission)->ConfirmedQuotaCooldown:
        try:
            from job_scout.storage.shared_index_github_fixture import (
                IndexGitHubJournalFixtureTransport,
            )
            from job_scout.storage.shared_index_v3_slot_checkpoint import propose_v3_source_cooldown

            record,before=self._begin(pin,key,"v3_cooldown")
            if type(self._transport) is IndexGitHubJournalFixtureTransport:
                self._transport.validate_v3_payload("v3_cooldown",now=now,checkpoint=before,plan=plan,admission=admission,
                    reservation=reservation,observed_at=observed_at,retry_after_seconds=retry_after_seconds)
            proposal=propose_v3_source_cooldown(before,plan,reservation,now=now,
                observed_at=observed_at,retry_after_seconds=retry_after_seconds,admission=admission)
            head=self._commit(record,before,proposal.checkpoint,key)
            return ConfirmedQuotaCooldown(head)
        except Exception:  # noqa: BLE001 -- uncertain response never relaxes hold.
            raise IndexJournalHeld("index quota checkpoint held") from None
