"""Portable, counter-only checkpoint for local quota accounting.

Data codec only, not a migration, issuer, or GitHub writer. Legacy frame 1/2
bytes remain exact. Frame 3 is exclusively the V2 aggregate (one distinct
YubHub bucket) and bounded source-wide Pegel/YubHub cooldowns. Version 1
runtime still rejects V2 state until independently authorized migration.
No job, Sheet, provider response or credential can enter this codec.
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
    validate_v2_snapshot,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE

MAX_COUNTER_CHECKPOINT_BYTES = 128 * 1024
_YUBHUB_COOLDOWN_SOURCE = "free-index:yubhub"


def _cooldown(row, *, v2):
    if row.query_id != PEGEL_COOLDOWN_KEY or row.discovery_source not in (
        {PEGEL_COOLDOWN_SOURCE, _YUBHUB_COOLDOWN_SOURCE} if v2 else {PEGEL_COOLDOWN_SOURCE}
    ):
        raise ValueError("non-counter cursor cannot enter quota checkpoint")
    until, observed = _pegel_cooldown_until(row.crawl_id, row.page, row.pages, row.updated_at)
    if row.discovery_source == _YUBHUB_COOLDOWN_SOURCE and (until - observed).total_seconds() < 600:
        raise ValueError("invalid YubHub quota cooldown")


def _aggregate_schema(rows):
    values = [
        row
        for row in rows
        if row.discovery_source == SHARED_INDEX_QUOTA_SOURCE and row.query_id == "__state__"
    ]
    if len(values) != 1:
        raise ValueError("authoritative aggregate missing")
    state = _decode(values[0].crawl_id, 1024)
    if (
        type(state) is not dict
        or type(state.get("version")) is not int
        or state["version"] not in {1, 2}
    ):
        raise ValueError("unsupported aggregate schema")
    return state["version"]


def encode_counter_checkpoint(rows: tuple[CursorImage, ...]) -> bytes:
    """Canonical bounded bytes; reject rather than truncate any pending charge."""
    ordered = _ordered(rows)
    v2 = _aggregate_schema(ordered) == 2
    holds = tuple(row for row in ordered if row.discovery_source != SHARED_INDEX_QUOTA_SOURCE)
    if len(holds) > (2 if v2 else 1):
        raise ValueError("non-counter cursor cannot enter quota checkpoint")
    for row in holds:
        _cooldown(row, v2=v2)
    _, state = (validate_v2_snapshot if v2 else _validate_v1_snapshot)(ordered)
    # Today’s settled rows cannot be pruned by the existing writer. Missing
    # one would permit its immutable run ordinal to be reserved again.
    prefixes = {"headcountlabs": "hcl", "pegel": "pegel"}
    if v2:
        prefixes["yubhub"] = "yub"
    current_requests = dict.fromkeys(prefixes, 0)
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
    if any(
        current_requests[source] != state[prefix + "_requests"]
        for source, prefix in prefixes.items()
    ):
        raise ValueError("incomplete current-day counter checkpoint")
    if v2:
        frame = {
            "version": 3,
            "rows": payload,
            "cooldowns": [
                [
                    row.discovery_source.removeprefix("free-index:"),
                    _decode(row.crawl_id, 4096),
                    row.updated_at,
                ]
                for row in holds
            ],
        }
    else:
        frame = {"version": 1, "rows": payload}
        if holds:
            hold = holds[0]
            frame = {
                "version": 2,
                "rows": payload,
                "pegel_cooldown": [_decode(hold.crawl_id, 4096), hold.updated_at],
            }
    raw = _encode(frame).encode("utf-8")
    if len(raw) > MAX_COUNTER_CHECKPOINT_BYTES:
        raise ValueError("counter checkpoint exceeds bound")
    return raw


def decode_counter_checkpoint(raw: bytes) -> tuple[CursorImage, ...]:
    """Validate format and cross-row invariants; never infer lineage/admission."""
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_COUNTER_CHECKPOINT_BYTES:
        raise ValueError("counter checkpoint exceeds bound")
    data = _decode(raw.decode("utf-8"), MAX_COUNTER_CHECKPOINT_BYTES)
    if (
        type(data) is not dict
        or type(data.get("version")) is not int
        or data["version"] not in {1, 2, 3}
        or type(data.get("rows")) is not list
    ):
        raise ValueError("unsupported counter checkpoint")
    expected_keys = {"version", "rows"}
    if data["version"] == 2:
        expected_keys.add("pegel_cooldown")
    elif data["version"] == 3:
        expected_keys.add("cooldowns")
    if set(data) != expected_keys:
        raise ValueError("unsupported counter checkpoint")
    rows = []
    for item in data["rows"]:
        if type(item) is not list or len(item) != 5:
            raise ValueError("malformed counter row")
        key, value, page, pages, updated_at = item
        rows.append(
            CursorImage(SHARED_INDEX_QUOTA_SOURCE, key, _encode(value), page, pages, updated_at)
        )
    if data["version"] == 2:
        hold = data["pegel_cooldown"]
        if type(hold) is not list or len(hold) != 2:
            raise ValueError("invalid Pegel quota cooldown")
        payload, observed = hold
        rows.append(
            CursorImage(PEGEL_COOLDOWN_SOURCE, PEGEL_COOLDOWN_KEY, _encode(payload), 0, 1, observed)
        )
    elif data["version"] == 3:
        holds = data["cooldowns"]
        if type(holds) is not list or len(holds) > 2:
            raise ValueError("invalid source quota cooldown")
        for item in holds:
            if type(item) is not list or len(item) != 3 or item[0] not in ("pegel", "yubhub"):
                raise ValueError("invalid source quota cooldown")
            source, payload, observed = item
            rows.append(
                CursorImage(
                    "free-index:" + source, PEGEL_COOLDOWN_KEY, _encode(payload), 0, 1, observed
                )
            )
    result = _ordered(tuple(rows))
    if encode_counter_checkpoint(result) != raw:
        raise ValueError("noncanonical counter checkpoint")
    return result
