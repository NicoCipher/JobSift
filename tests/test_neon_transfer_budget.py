"""Pure transfer admission arithmetic; no DB/API/credential/connection test."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from job_scout.neon_transfer_budget import (
    TRANSFER_CEILING_BYTES,
    TRANSFER_LIMIT_BYTES,
    TRANSFER_RESERVE_BYTES,
    TransferEvidence,
    transfer_admission,
)

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
EVIDENCE = TransferEvidence(
    org_id="synthetic-org",
    project_id="synthetic-project",
    period_start=datetime(2026, 12, 1, tzinfo=UTC),
    period_end=datetime(2027, 1, 1, tzinfo=UTC),
    captured_at=NOW,
    metadata_updated_at=NOW,
    telemetry_confirmed=True,
    account_scope_confirmed=True,
    outstanding_complete=True,
    other_consumers_accounted=True,
    limit_bytes=5_000_000_000,
    used_bytes=3_800_000_000,
    outstanding_bytes=100_000_000,
)
ARGS = {
    "expected_org_id": "synthetic-org",
    "expected_project_id": "synthetic-project",
    "now": NOW,
    "operation_ceiling_bytes": 100_000_000,
    "operation_deadline": NOW + timedelta(minutes=5),
}


def admission(evidence=EVIDENCE, **changes):
    return transfer_admission(evidence, **(ARGS | changes))


def test_exact_decimal_ceiling_is_only_eligible_for_reservation():
    assert TRANSFER_LIMIT_BYTES == 5_000_000_000
    assert TRANSFER_CEILING_BYTES == 4_000_000_000
    assert TRANSFER_RESERVE_BYTES == 1_000_000_000
    assert admission() == "eligible_for_reservation"
    assert admission(operation_ceiling_bytes=100_000_001) == "hold_transfer_ceiling"
    assert admission(replace(EVIDENCE, used_bytes=3_800_000_001)) == "hold_transfer_ceiling"
    # Before the new explicit December window, the normal 4.0 GB rule applies.
    assert admission(replace(EVIDENCE, used_bytes=4_500_000_000)) == "hold_transfer_ceiling"
    zero = replace(EVIDENCE, used_bytes=0, outstanding_bytes=0)
    assert admission(zero, operation_ceiling_bytes=4_000_000_000) == "eligible_for_reservation"
    assert admission(zero, operation_ceiling_bytes=4_000_000_001) == "hold_transfer_ceiling"
    # Zero outstanding is permitted only with independent completeness proofs.
    assert admission(replace(EVIDENCE, outstanding_bytes=0)) == "eligible_for_reservation"


def test_exact_owner_approved_december_window_and_january_reset():
    approved_at = datetime(2026, 12, 27, 19, 41, 50, tzinfo=UTC)

    def at(moment, *, used=4_583_726_838, outstanding=100_000_000, ceiling=16_273_162,
           **evidence_changes):
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start.replace(year=2027, month=1) if start.month == 12
               else start.replace(month=2))
        evidence = replace(
            EVIDENCE, period_start=start, period_end=end, captured_at=moment,
            metadata_updated_at=moment, used_bytes=used, outstanding_bytes=outstanding,
            **evidence_changes,
        )
        return admission(evidence, now=moment, operation_ceiling_bytes=ceiling,
                         operation_deadline=moment + timedelta(seconds=1))

    assert at(approved_at - timedelta(seconds=1)) == "hold_transfer_ceiling"
    assert at(approved_at) == "eligible_for_reservation"
    assert at(approved_at, ceiling=16_273_163) == "hold_transfer_ceiling"
    assert at(approved_at, used=0, outstanding=0, ceiling=4_000_000_000) == "eligible_for_reservation"
    assert at(approved_at, used=0, outstanding=0, ceiling=4_000_000_001) == "hold_transfer_ceiling"
    assert at(approved_at, outstanding_complete=False) == "hold_scope_unverified"
    assert at(approved_at, other_consumers_accounted=False) == "hold_scope_unverified"
    assert at(datetime(2026, 12, 31, 23, 59, 58, tzinfo=UTC)) == "eligible_for_reservation"
    january = datetime(2027, 1, 1, tzinfo=UTC)
    assert at(january) == "hold_transfer_ceiling"
    assert at(january, used=3_800_000_000, ceiling=100_000_000) == "eligible_for_reservation"
    assert at(january, used=3_800_000_000, ceiling=100_000_001) == "hold_transfer_ceiling"


@pytest.mark.parametrize(
    "changes",
    [
        {"operation_ceiling_bytes": True},
        {"operation_ceiling_bytes": 0},
        {"operation_ceiling_bytes": -1},
        {"operation_ceiling_bytes": 100_000_000.0},
        {"operation_ceiling_bytes": "100000000"},
        {"operation_ceiling_bytes": None},
        {"operation_deadline": datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)},
        {"operation_deadline": datetime(2027, 1, 1, tzinfo=UTC)},
        {"operation_deadline": NOW},
        {"expected_org_id": "another-org"},
        {"expected_project_id": "another-project"},
        {"expected_org_id": " synthetic-org"},
        {"expected_project_id": None},
        {"now": NOW.replace(tzinfo=None)},
    ],
)
def test_operation_or_expected_scope_must_be_exact(changes):
    assert admission(**changes).startswith("hold_")


@pytest.mark.parametrize(
    "changes",
    [
        {"org_id": "another-org"},
        {"project_id": "another-project"},
        {"org_id": ""},
        {"used_bytes": "4500000000"},
        {"used_bytes": float("nan")},
        {"used_bytes": True},
        {"used_bytes": -1},
        {"used_bytes": None},
        {"used_bytes": 5_000_000_001},
        {"outstanding_bytes": -1},
        {"outstanding_bytes": 100_000_000.5},
        {"outstanding_bytes": None},
        {"outstanding_bytes": True},
        {"limit_bytes": 5 * 1024**3},
        {"limit_bytes": 5_000_000_000.0},
        {"telemetry_confirmed": 1},
        {"telemetry_confirmed": False},
        {"account_scope_confirmed": False},
        {"outstanding_complete": False},
        {"other_consumers_accounted": False},
        {
            "captured_at": NOW - timedelta(seconds=901),
            "metadata_updated_at": NOW - timedelta(seconds=901),
        },
        {"metadata_updated_at": NOW - timedelta(seconds=1801)},
        {"captured_at": NOW + timedelta(seconds=1)},
        {"metadata_updated_at": NOW + timedelta(seconds=1)},
        {"period_end": datetime(2027, 1, 2, tzinfo=UTC)},
        {"period_start": datetime(2026, 11, 1, tzinfo=UTC)},
        {"captured_at": NOW.replace(tzinfo=None)},
        {"captured_at": NOW.astimezone(timezone(timedelta(hours=1)))},
    ],
)
def test_unverified_or_malformed_evidence_holds(changes):
    outcome = admission(replace(EVIDENCE, **changes))
    assert outcome.startswith("hold_")
    assert "synthetic" not in outcome


def test_missing_and_self_describing_mapping_are_not_trusted_evidence():
    assert admission(None) == "hold_evidence_unavailable"
    assert admission(dict(EVIDENCE.__dict__)) == "hold_evidence_unavailable"
    assert "synthetic-org" not in repr(EVIDENCE) and "synthetic-project" not in repr(EVIDENCE)


def test_inclusive_freshness_edges_and_exact_month_rollover():
    assert (
        admission(
            replace(
                EVIDENCE,
                captured_at=NOW - timedelta(minutes=15),
                metadata_updated_at=NOW - timedelta(minutes=30),
            )
        )
        == "eligible_for_reservation"
    )
    rollover = datetime(2027, 1, 1, tzinfo=UTC)
    assert (
        admission(now=rollover, operation_deadline=rollover + timedelta(minutes=5))
        == "hold_period_unverified"
    )
    january = replace(
        EVIDENCE,
        period_start=rollover,
        period_end=datetime(2027, 2, 1, tzinfo=UTC),
        captured_at=rollover,
        metadata_updated_at=rollover,
    )
    assert (
        admission(january, now=rollover, operation_deadline=rollover + timedelta(minutes=5))
        == "eligible_for_reservation"
    )
