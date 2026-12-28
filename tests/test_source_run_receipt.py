from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from job_scout.source_run_receipt import (
    SourceRunReceipt,
    SourceRunStatus,
    SourceSlotIdentity,
    match_source_run_status,
)


@pytest.fixture
def slot():
    return SourceSlotIdentity(datetime(2026, 8, 1, 12, tzinfo=UTC), "a" * 64)


def test_same_hour_manual_and_scheduled_status_join_exact_receipt(slot):
    pending = SourceRunReceipt(slot, 101, "reserved", "b" * 40)
    # Manual and scheduled UI requests can have different UUIDs, but status
    # is keyed by the same scoped hour rather than either request UUID.
    for _request_uuid in ("manual-fixture", "scheduled-fixture"):
        assert match_source_run_status(slot, (pending,)) == SourceRunStatus("pending", 101)
    settled = replace(pending, state="settled", terminal_evidence_sha256="c" * 64)
    assert match_source_run_status(slot, (settled,)) == SourceRunStatus("settled", 101)


def test_different_hour_or_scope_cannot_join(slot):
    receipt = SourceRunReceipt(slot, 101, "reserved", "b" * 40)
    assert match_source_run_status(replace(slot, original_hour=slot.original_hour + timedelta(hours=1)), (receipt,)) == SourceRunStatus("unknown")
    assert match_source_run_status(replace(slot, source_scope_sha256="d" * 64), (receipt,)) == SourceRunStatus("unknown")


def test_missing_ambiguous_or_unsettled_is_not_terminal(slot):
    pending = SourceRunReceipt(slot, 101, "reserved", "b" * 40)
    assert match_source_run_status(slot, ()) == SourceRunStatus("unknown")
    assert match_source_run_status(slot, (pending, replace(pending, run_id=102))) == SourceRunStatus("unknown")
    assert match_source_run_status(slot, (replace(pending, state="settled"),)) == SourceRunStatus("unknown")
    assert match_source_run_status(slot, (replace(pending, state="held"),)) == SourceRunStatus("held", 101)


def test_invalid_slot_or_evidence_holds(slot):
    pending = SourceRunReceipt(slot, 101, "reserved", "b" * 40)
    assert match_source_run_status(replace(slot, original_hour=slot.original_hour + timedelta(minutes=1)), (pending,)) == SourceRunStatus("unknown")
    assert match_source_run_status(slot, (replace(pending, checkpoint_sha="unknown"),)) == SourceRunStatus("unknown")
    assert match_source_run_status(slot, (replace(pending, terminal_evidence_sha256="c" * 64),)) == SourceRunStatus("unknown")


def test_exact_protected_source_artifact_is_status_only():
    import hashlib
    from dataclasses import replace
    from datetime import UTC, datetime

    import pytest

    from job_scout.source_run_receipt import (
        SourceRunReceipt,
        SourceSlotIdentity,
        VerifiedSourceReceiptArtifact,
        read_verified_source_receipt,
        source_receipt_bytes,
    )
    slot=SourceSlotIdentity(datetime(2026,12,28,20,tzinfo=UTC),'a'*64)
    receipt=SourceRunReceipt(slot,321,'settled','b'*40,'c'*64)
    raw=source_receipt_bytes(receipt)
    provenance=VerifiedSourceReceiptArtifact(1356268330,'.github/workflows/refresh-live-inventory.yml',
        321,'d'*40,1,slot,hashlib.sha256(raw).hexdigest())
    assert read_verified_source_receipt(raw,provenance=provenance,authorize=lambda actual:actual==provenance)==receipt
    for bad in (replace(provenance,run_id=322),replace(provenance,attempt=2),
                replace(provenance,workflow='.github/workflows/review-source-search.yml'),
                replace(provenance,slot=replace(slot,source_scope_sha256='e'*64)),
                replace(provenance,content_sha256='f'*64)):
        with pytest.raises(ValueError):
            read_verified_source_receipt(raw,provenance=bad,authorize=lambda _:True)
    with pytest.raises(ValueError):
        read_verified_source_receipt(raw,provenance=provenance,authorize=lambda _:False)
