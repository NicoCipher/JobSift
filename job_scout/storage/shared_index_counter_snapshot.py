"""Portable, counter-only checkpoint for local quota accounting.

This is a data codec, not an issuer or a GitHub writer. A caller must obtain
an independently authenticated complete predecessor and reconcile all source
cooldowns before admission. No job, Sheet, provider response or credential
can be included. Only existing v1 quota rows are supported. Late settlement
of earlier-day reservations may produce today’s aggregate requests without
retained current-day run rows. Such checkpoints intentionally hold until
independent reconciliation explains the discrepancy; they cannot restore.
"""
from __future__ import annotations

from job_scout.storage.shared_index_quota import _decode, _encode
from job_scout.storage.shared_quota_v2_preview import (
    CursorImage,
    _ordered,
    _validate_v1_snapshot,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE

MAX_COUNTER_CHECKPOINT_BYTES = 128 * 1024


def encode_counter_checkpoint(rows: tuple[CursorImage, ...]) -> bytes:
    """Canonical bounded bytes; reject rather than truncate any pending charge."""
    ordered = _ordered(rows)
    if any(row.discovery_source != SHARED_INDEX_QUOTA_SOURCE for row in ordered):
        raise ValueError("non-counter cursor cannot enter quota checkpoint")
    _, state = _validate_v1_snapshot(ordered)
    # Today’s settled rows cannot be pruned by the existing writer. Missing
    # one would permit its immutable run ordinal to be reserved again. An
    # earlier-day settlement can produce the same discrepancy, so without
    # an independent reconciliation witness both cases must hold.
    current_requests = {"headcountlabs": 0, "pegel": 0}
    payload = []
    for row in ordered:
        value = _decode(row.crawl_id, 4096)
        if _encode(value) != row.crawl_id:
            raise ValueError("noncanonical counter row")
        if row.query_id.startswith("run:" + state["day"] + ":"):
            for _, source, _, _, _ in value["attempts"]:
                current_requests[source] += 1
        payload.append([row.query_id, value, row.page, row.pages, row.updated_at])
    if (current_requests["headcountlabs"] != state["hcl_requests"]
            or current_requests["pegel"] != state["pegel_requests"]):
        raise ValueError("incomplete current-day counter checkpoint")
    raw = _encode({"version": 1, "rows": payload}).encode("utf-8")
    if len(raw) > MAX_COUNTER_CHECKPOINT_BYTES:
        raise ValueError("counter checkpoint exceeds bound")
    return raw


def decode_counter_checkpoint(raw: bytes) -> tuple[CursorImage, ...]:
    """Validate exact format and all existing cross-row quota invariants.

    A structurally valid checkpoint alone does not establish its lineage,
    freshness, completeness, source admission, or authorization.
    """
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_COUNTER_CHECKPOINT_BYTES:
        raise ValueError("counter checkpoint exceeds bound")
    data = _decode(raw.decode("utf-8"), MAX_COUNTER_CHECKPOINT_BYTES)
    if (type(data) is not dict or set(data) != {"version", "rows"}
            or type(data["version"]) is not int or data["version"] != 1
            or type(data["rows"]) is not list):
        raise ValueError("unsupported counter checkpoint")
    rows = []
    for item in data["rows"]:
        if type(item) is not list or len(item) != 5:
            raise ValueError("malformed counter row")
        key, value, page, pages, updated_at = item
        rows.append(CursorImage(SHARED_INDEX_QUOTA_SOURCE, key, _encode(value),
                                page, pages, updated_at))
    result = _ordered(tuple(rows))
    if encode_counter_checkpoint(result) != raw:
        raise ValueError("noncanonical counter checkpoint")
    return result
