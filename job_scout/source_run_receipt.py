"""Match already-verified source run receipts for operator status only.

This module neither issues authority nor starts a workflow or source request.
Only the trusted status reader may supply authenticated durable receipts.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal


@dataclass(frozen=True, repr=False)
class SourceSlotIdentity:
    original_hour: datetime
    source_scope_sha256: str


@dataclass(frozen=True, repr=False)
class SourceRunReceipt:
    slot: SourceSlotIdentity
    run_id: int
    state: Literal["reserved", "settled", "held"]
    checkpoint_sha: str
    terminal_evidence_sha256: str | None = None


@dataclass(frozen=True)
class SourceRunStatus:
    state: Literal["pending", "settled", "held", "unknown"]
    run_id: int | None = None


def _hex(value: object, length: int) -> bool:
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def _valid_slot(slot: object) -> bool:
    return (
        type(slot) is SourceSlotIdentity
        and type(slot.original_hour) is datetime and slot.original_hour.tzinfo is UTC
        and slot.original_hour == slot.original_hour.replace(minute=0, second=0, microsecond=0)
        and _hex(slot.source_scope_sha256, 64)
    )


def match_source_run_status(slot: SourceSlotIdentity, receipts: tuple[SourceRunReceipt, ...]) -> SourceRunStatus:
    """One compatible receipt per hour, with no dispatch or retry instruction.

    A UUID identifies an operator request, not a new source slot. Missing,
    ambiguous and incomplete evidence cannot become permission to retry.
    This is status correlation, never a publishing or charging grant.
    """
    unknown = SourceRunStatus("unknown")
    if not _valid_slot(slot) or type(receipts) is not tuple:
        return unknown
    if any(type(r) is not SourceRunReceipt or not _valid_slot(r.slot) for r in receipts):
        return unknown
    candidates = tuple(r for r in receipts if r.slot == slot)
    if len(candidates) != 1:
        return unknown
    receipt, = candidates
    if (type(receipt.run_id) is not int or receipt.run_id <= 0
            or not _hex(receipt.checkpoint_sha, 40)
            or receipt.state not in {"reserved", "settled", "held"}):
        return unknown
    if receipt.state == "settled":
        if not _hex(receipt.terminal_evidence_sha256, 64):
            return unknown
        return SourceRunStatus("settled", receipt.run_id)
    if receipt.terminal_evidence_sha256 is not None:
        return unknown
    return SourceRunStatus("pending" if receipt.state == "reserved" else "held", receipt.run_id)


@dataclass(frozen=True,repr=False)
class VerifiedSourceReceiptArtifact:
    """Current independently checked GitHub artifact and protected run provenance."""
    repository_id: int
    workflow: str
    run_id: int
    run_head: str
    attempt: int
    slot: SourceSlotIdentity
    content_sha256: str


def source_receipt_bytes(receipt):
    """Bound aggregate artifact only; never put links, brief, secrets or jobs here."""
    import json
    if (type(receipt) is not SourceRunReceipt or not _valid_slot(receipt.slot)
            or type(receipt.run_id) is not int or receipt.run_id<=0
            or not _hex(receipt.checkpoint_sha,40)
            or receipt.state not in {'reserved','settled','held'}
            or (receipt.state=='settled' and not _hex(receipt.terminal_evidence_sha256,64))
            or (receipt.state!='settled' and receipt.terminal_evidence_sha256 is not None)):
        raise ValueError('source receipt held')
    record={'version':'jobsift-source-run-receipt-v1','original_hour':receipt.slot.original_hour.isoformat(),
        'source_scope_sha256':receipt.slot.source_scope_sha256,'run_id':receipt.run_id,
        'state':receipt.state,'checkpoint_sha':receipt.checkpoint_sha,
        'terminal_evidence_sha256':receipt.terminal_evidence_sha256}
    return json.dumps(record,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()


def read_verified_source_receipt(raw,*,provenance,authorize):
    """Read an exact authenticated hosted artifact, not arbitrary run metadata.

    An actual reader must establish the repository/workflow/run/artifact
    identity and content digest independently. A raw JSON response grants
    neither source authority nor a dispatch or retry.
    """
    import hashlib
    import json

    from job_scout.publication_grant_policy import _unique
    try:
        if (type(raw) is not bytes or not 0<len(raw)<=2048
                or type(provenance) is not VerifiedSourceReceiptArtifact
                or provenance.repository_id!=1356268330
                or provenance.workflow!='.github/workflows/refresh-live-inventory.yml'
                or type(provenance.run_id) is not int or provenance.run_id<=0
                or not _hex(provenance.run_head,40) or type(provenance.attempt) is not int or provenance.attempt!=1
                or not _valid_slot(provenance.slot) or not _hex(provenance.content_sha256,64)
                or hashlib.sha256(raw).hexdigest()!=provenance.content_sha256
                or authorize(provenance) is not True):
            raise ValueError('source receipt held')
        parsed=json.loads(raw,object_pairs_hook=_unique)
        if type(parsed) is not dict or parsed.get('version')!='jobsift-source-run-receipt-v1':
            raise ValueError('source receipt held')
        slot=SourceSlotIdentity(datetime.fromisoformat(parsed['original_hour']),parsed['source_scope_sha256'])
        result=SourceRunReceipt(slot,parsed['run_id'],parsed['state'],parsed['checkpoint_sha'],
            parsed['terminal_evidence_sha256'])
        if (slot!=provenance.slot or result.run_id!=provenance.run_id or source_receipt_bytes(result)!=raw
                or authorize(provenance) is not True):
            raise ValueError('source receipt held')
        return result
    except Exception:  # noqa: BLE001 -- no raw artifact or owner policy details.
        raise ValueError('source receipt held') from None
