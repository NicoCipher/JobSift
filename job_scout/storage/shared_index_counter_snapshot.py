"""Portable, counter-only checkpoint for local quota accounting.

This is a data codec, not an issuer or a GitHub writer. A caller must obtain
an independently authenticated complete predecessor and reconcile all source
cooldowns before admission. No job, Sheet, provider response or credential
can be included. Version 1 bytes are preserved; version 2 adds only one bounded Pegel cooldown. Late settlement
of earlier-day reservations may produce today’s aggregate requests without
retained current-day run rows. Such checkpoints intentionally hold until
independent reconciliation explains the discrepancy; they cannot restore.
"""
from __future__ import annotations

from job_scout.storage.shared_index_quota import (
    PEGEL_COOLDOWN_KEY,
    PEGEL_COOLDOWN_SOURCE,
    _decode,
    _encode,
    _pegel_cooldown_until,
)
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
    holds = tuple(row for row in ordered if row.discovery_source != SHARED_INDEX_QUOTA_SOURCE)
    if len(holds) > 1 or any(
        row.discovery_source != PEGEL_COOLDOWN_SOURCE or row.query_id != PEGEL_COOLDOWN_KEY
        for row in holds
    ):
        raise ValueError("non-counter cursor cannot enter quota checkpoint")
    for row in holds:
        _pegel_cooldown_until(row.crawl_id, row.page, row.pages, row.updated_at)
    _, state = _validate_v1_snapshot(ordered)
    # Today’s settled rows cannot be pruned by the existing writer. Missing
    # one would permit its immutable run ordinal to be reserved again. An
    # earlier-day settlement can produce the same discrepancy, so without
    # an independent reconciliation witness both cases must hold.
    current_requests = {"headcountlabs": 0, "pegel": 0}
    payload = []
    for row in ordered:
        if row.discovery_source != SHARED_INDEX_QUOTA_SOURCE:
            continue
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
    frame = {"version": 1, "rows": payload}
    if holds:
        hold = holds[0]
        frame = {"version": 2, "rows": payload,
                 "pegel_cooldown": [_decode(hold.crawl_id, 4096), hold.updated_at]}
    raw = _encode(frame).encode("utf-8")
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
    if (type(data) is not dict or type(data.get("version")) is not int
            or data["version"] not in {1, 2} or type(data.get("rows")) is not list):
        raise ValueError("unsupported counter checkpoint")
    expected_keys = {"version", "rows"}
    if data["version"] == 2:
        expected_keys.add("pegel_cooldown")
    if set(data) != expected_keys:
        raise ValueError("unsupported counter checkpoint")
    rows = []
    for item in data["rows"]:
        if type(item) is not list or len(item) != 5:
            raise ValueError("malformed counter row")
        key, value, page, pages, updated_at = item
        rows.append(CursorImage(SHARED_INDEX_QUOTA_SOURCE, key, _encode(value),
                                page, pages, updated_at))
    if data["version"] == 2:
        hold = data["pegel_cooldown"]
        if type(hold) is not list or len(hold) != 2:
            raise ValueError("invalid Pegel quota cooldown")
        payload, observed = hold
        rows.append(CursorImage(PEGEL_COOLDOWN_SOURCE, PEGEL_COOLDOWN_KEY,
                                _encode(payload), 0, 1, observed))
    result = _ordered(tuple(rows))
    if encode_counter_checkpoint(result) != raw:
        raise ValueError("noncanonical counter checkpoint")
    return result
