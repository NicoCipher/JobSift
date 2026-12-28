"""Pure post-reset V1 -> V2 aggregate / V3 frame transition.

No migration can run in the old hosted transport. This proposal only validates
an exact current post-bootstrap image and independent protected continuity
witness; it grants no admission, creates no guessed previous-month debt and
does not clear pending/halt/cooldown state.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from job_scout.headcount_daily_bootstrap import VerifiedBootstrapReset
from job_scout.headcount_usage_fields import _month_reset
from job_scout.storage.shared_index_counter_snapshot import (
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_journal import (
    ConfirmedQuotaSettlement,
    IndexCheckpointPin,
    _sha,
)
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    Reservation,
    _decode,
    _encode,
    _integer,
    _uuid4,
)
from job_scout.storage.shared_index_slot_checkpoint import _bootstrap_scope
from job_scout.storage.shared_quota_v2_preview import validate_v2_snapshot

_RESET = datetime(2027, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, repr=False)
class VerifiedResetMigrationWitness:
    predecessor: IndexCheckpointPin
    bootstrap: VerifiedBootstrapReset = field(repr=False)
    verified_at: datetime
    expires_at: datetime
    # Exact authenticated protected owner-run evidence must be checked by the
    # hosted operation before this object can be accepted for a real CAS.
    source_continuity_sha256: str = field(repr=False)
    account_key_sha256: str = field(repr=False)
    all_non_headcount_sources_held: bool
    no_unjournaled_new_month_usage: bool
    no_unresolved_prior_egress: bool


def propose_post_reset_v3_migration(
    checkpoint: bytes,
    *,
    now: datetime,
    witness: VerifiedResetMigrationWitness,
    predecessor: IndexCheckpointPin,
) -> bytes:
    """Return the exact successor; does not write anything or grant egress."""
    if (
        type(now) is not datetime
        or now.tzinfo is not UTC
        or not _RESET <= now < _RESET + timedelta(days=1)
        or type(witness) is not VerifiedResetMigrationWitness
        or type(predecessor) is not IndexCheckpointPin
        or witness.predecessor != predecessor
        or not all(
            _sha(value, length)
            for value, length in (
                (predecessor.head, 40),
                (predecessor.parent, 40),
                (predecessor.ciphertext_sha256, 64),
                (witness.source_continuity_sha256, 64),
                (witness.account_key_sha256, 64),
            )
        )
        or predecessor.head == predecessor.parent
        or type(witness.verified_at) is not datetime
        or witness.verified_at.tzinfo is not UTC
        or type(witness.expires_at) is not datetime
        or witness.expires_at.tzinfo is not UTC
        or not _RESET
        <= witness.verified_at
        <= now
        < witness.expires_at
        <= witness.verified_at + timedelta(minutes=10)
        or not all(
            flag is True
            for flag in (
                witness.all_non_headcount_sources_held,
                witness.no_unjournaled_new_month_usage,
                witness.no_unresolved_prior_egress,
            )
        )
    ):
        raise ValueError("verified post-reset migration held")
    boot = witness.bootstrap
    if (
        type(boot) is not VerifiedBootstrapReset
        or boot.account_key_sha256 != witness.account_key_sha256
        or type(boot.observed_at) is not datetime
        or boot.observed_at.tzinfo is not UTC
        or not _RESET <= boot.observed_at <= witness.verified_at
        or now - boot.observed_at > timedelta(minutes=10)
        or type(boot.next_reset) is not datetime
        or boot.next_reset.tzinfo is not UTC
        or boot.next_reset != _month_reset(now)
        or not _sha(boot.charge_head, 40)
        or boot.charge_head != predecessor.parent
        or type(boot.settlement) is not ConfirmedQuotaSettlement
        or boot.settlement.checkpoint_head != predecessor.head
        or boot.settlement.admission_authority is not False
        or type(boot.settlement.settled_count) is not int
        or boot.settlement.settled_count != 1
        or type(boot.settlement.held_count) is not int
        or boot.settlement.held_count != 0
        or type(boot.floor) is not ProviderFloor
        or boot.floor.day != now.date().isoformat()
        or boot.floor.month != now.strftime("%Y-%m")
        or not _integer(boot.floor.records)
        or not _integer(boot.floor.requests)
        or type(boot.permit) is not Reservation
        or boot.permit.scope != _bootstrap_scope(now)
        or type(boot.permit.ordinal) is not int
        or boot.permit.ordinal != 0
        or boot.permit.source != "headcountlabs"
        or type(boot.permit.max_records) is not int
        or boot.permit.max_records != 0
        or boot.permit.bootstrap is not True
        or not _uuid4(boot.permit.token)
    ):
        raise ValueError("verified post-reset bootstrap held")
    rows = decode_counter_checkpoint(checkpoint)
    aggregate = next(row for row in rows if row.query_id == "__state__")
    state = _decode(aggregate.crawl_id, 1024)
    marker = next(
        (_decode(row.crawl_id, 1024) for row in rows if row.query_id == "__bootstrap__"), None
    )
    if (
        state["version"] != 1
        or state["day"] != now.date().isoformat()
        or state["month"] != now.strftime("%Y-%m")
        or state["halted"] is not False
        or state["pending_attempts"] != 0
        or state["day_pending_attempts"] != 0
        or any(
            state[name] != 0
            for name in (
                "hcl_pending",
                "pegel_pending",
                "hcl_confirmed",
                "pegel_confirmed",
                "pegel_requests",
            )
        )
        or state["hcl_requests"] != 1
        or state["provider_records"] != boot.floor.records
        or state["provider_requests"] != boot.floor.requests
        or not boot.observed_at <= datetime.fromisoformat(state["last_at"]) <= now
        or marker
        != {
            "day": state["day"],
            "token": boot.permit.token,
            "ready": True,
            "owner": boot.permit.scope.run_id,
        }
    ):
        raise ValueError("post-reset predecessor held")
    current = [row for row in rows if row.query_id.startswith("run:" + state["day"] + ":")]
    if len(current) != 1 or current[0].query_id != "run:" + boot.permit.scope.run_id:
        raise ValueError("unexpected post-reset activity")
    run = _decode(current[0].crawl_id, 4096)
    if run != {
        "record_cap": 0,
        "request_cap": 1,
        "attempts": [[boot.permit.token, "headcountlabs", 0, 0, True]],
    }:
        raise ValueError("bootstrap commitment changed")
    successor = {**state, "version": 2, "yub_confirmed": 0, "yub_pending": 0, "yub_requests": 0}
    updated = tuple(
        replace(row, crawl_id=_encode(successor)) if row == aggregate else row for row in rows
    )
    validate_v2_snapshot(updated)
    return encode_counter_checkpoint(updated)
