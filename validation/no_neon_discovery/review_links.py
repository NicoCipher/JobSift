"""Build, deduplicate, and seal review-only lead snapshots for the private Review page.

Encrypted payloads reuse JobSift's existing v1 AES-256-GCM envelope format so
public GitHub Actions logs and artifacts never carry plaintext lead links.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.history import source_identity

SEALED_MARKER = "JOBSIFT_SOURCE_REVIEW_SEALED="
REVIEW_WINDOW = timedelta(hours=72)
MAX_REVIEW_ROWS_PER_PROVIDER = 100
MAX_SNAPSHOT_ITEMS = 500
MAX_SEALED_BYTES = 1_500_000
AGREED_PROVIDERS = frozenset({
    "greenhouse", "ashby", "lever", "smartrecruiters", "workday", "workable",
    "personio", "teamtailor", "recruitee", "pinpoint", "breezy", "gem",
})
_TEAMTAILOR_ID = re.compile(r"^/jobs/([1-9][0-9]{0,19})-[a-z0-9][a-z0-9-]{0,220}/?$")
_PERSONIO_ID = re.compile(r"^/job/([1-9][0-9]{0,19})/?$")
_BREEZY_ID = re.compile(r"^/p/([a-f0-9]{10,32})(?:-[a-z0-9][a-z0-9-]{0,159})?/?$")
_PINPOINT_ID = re.compile(r"^/en/postings/([a-f0-9-]{36})/?$")
_RECRUITEE_SLUG = re.compile(r"^(?:/l/[a-z]{2}(?:-[a-zA-Z]{2})?)?/o/([a-z0-9][a-z0-9-]{0,249})/?$")
_WORKABLE_CODE = re.compile(r"^(?:/[^/]+)?/j/([A-Za-z0-9]{4,32})(?:/apply)?/?$")
_GEM_POST = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/([A-Za-z0-9_-]{1,200})/?$")
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f\\]")


def _clean_url(value: object) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 2000 or not value.isascii():
        return None
    if _CONTROL_OR_SPACE.search(value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username or parsed.password
        or parsed.port not in {None, 443}
        or parsed.fragment
    ):
        return None
    return urlunsplit(("https", parsed.hostname.casefold(), parsed.path, parsed.query, ""))


def _parse_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def canonical_lead_key(provider: str, url: str) -> str:
    """Return a stable replay-dedupe identity for a validated HTTPS lead URL."""
    source, board, posting = source_identity(url)
    if source == provider and board and posting:
        return f"{provider}:{board.casefold()}:{posting}"
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    path = parsed.path
    if provider == "teamtailor" and (match := _TEAMTAILOR_ID.fullmatch(path)):
        return f"teamtailor:{host}:{match[1]}"
    if provider == "personio" and (match := _PERSONIO_ID.fullmatch(path)):
        return f"personio:{host}:{match[1]}"
    if provider == "breezy" and (match := _BREEZY_ID.fullmatch(path)):
        return f"breezy:{host}:{match[1]}"
    if provider == "pinpoint" and (match := _PINPOINT_ID.fullmatch(path)):
        return f"pinpoint:{host}:{match[1]}"
    if provider == "recruitee" and (match := _RECRUITEE_SLUG.fullmatch(path)):
        return f"recruitee:{host}:{match[1]}"
    if provider == "workable" and (match := _WORKABLE_CODE.fullmatch(path)):
        return f"workable:{host}:{match[1].upper()}"
    if provider == "gem" and host == "jobs.gem.com" and (match := _GEM_POST.fullmatch(path)):
        return f"gem:{match[1].casefold()}:{match[2]}"
    canonical_path = urlunsplit(("https", host, path.rstrip("/"), "", ""))
    digest = hashlib.sha256(canonical_path.encode("utf-8")).hexdigest()[:24]
    return f"{provider}:{host}:{digest}"


def _clean_text(value: object, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > max_len:
        return None
    return text


def _normalize_row(
    provider: str,
    board: str | None,
    raw: object,
    *,
    now: datetime,
    existing_first_seen: datetime | None = None,
) -> dict[str, object] | None:
    if provider not in AGREED_PROVIDERS or not isinstance(raw, dict):
        return None
    if raw.get("first_publication_verified") is True or raw.get("delivery_eligible") is True:
        return None
    url = _clean_url(raw.get("url"))
    title = _clean_text(raw.get("title"), 300)
    if url is None or title is None:
        return None
    posting_signal = None
    raw_signal = raw.get("posting_signal")
    if raw_signal is not None:
        stamp = _parse_instant(raw_signal)
        if stamp is None or stamp > now:
            return None
        if stamp < now - REVIEW_WINDOW:
            return None
        posting_signal = stamp.isoformat()
    first_seen = _parse_instant(raw.get("first_seen_at")) or existing_first_seen or now
    if first_seen > now:
        return None
    if posting_signal is None and first_seen < now - REVIEW_WINDOW:
        return None
    last_seen = _parse_instant(raw.get("last_seen_at")) or now
    last_seen = min(last_seen, now)
    reason = _clean_text(
        raw.get("review_reason") or raw.get("match_signal") or raw.get("posting_signal_source"),
        120,
    ) or "needs_review"
    board_text = _clean_text(board, 250) if board is not None else None
    return {
        "id": canonical_lead_key(provider, url),
        "provider": provider,
        "board": board_text,
        "title": title,
        "url": url,
        "posting_signal": posting_signal,
        "first_seen_at": first_seen.isoformat(),
        "last_seen_at": last_seen.isoformat(),
        "review_reason": reason,
        "delivery_disposition": "unverified_review_only",
        "delivery_eligible": False,
        "first_publication_verified": False,
        "status": "needs_review",
    }


def merge_review_items(
    existing: list[dict[str, object]],
    incoming: list[dict[str, object]],
    *,
    now: datetime,
) -> list[dict[str, object]]:
    """Deduplicate review leads across replays while expiring rows past 72 hours."""
    if now.utcoffset() is None:
        raise ValueError("review merge requires an explicit timezone")
    now = now.astimezone(UTC)
    merged: dict[str, dict[str, object]] = {}
    for raw in (*existing, *incoming):
        if not isinstance(raw, dict):
            continue
        provider = raw.get("provider")
        if not isinstance(provider, str) or provider not in AGREED_PROVIDERS:
            continue
        url = _clean_url(raw.get("url"))
        if url is None:
            continue
        key = canonical_lead_key(provider, url)
        prior = merged.get(key)
        prior_first = _parse_instant(prior.get("first_seen_at")) if prior else None
        item = _normalize_row(
            provider,
            raw.get("board") if isinstance(raw.get("board"), str) else None,
            raw,
            now=now,
            existing_first_seen=prior_first,
        )
        if item is None:
            continue
        if prior is not None:
            # Preserve earliest seen/posting timestamps when replaying the same lead.
            item_first = _parse_instant(item["first_seen_at"])
            if prior_first and item_first and prior_first < item_first:
                item["first_seen_at"] = prior_first.isoformat()
            prior_signal = _parse_instant(prior.get("posting_signal"))
            item_signal = _parse_instant(item.get("posting_signal"))
            if prior_signal and (item_signal is None or prior_signal < item_signal):
                item["posting_signal"] = prior_signal.isoformat()
        merged[key] = item

    def sort_key(row: dict[str, object]) -> tuple[int, float, str]:
        stamp = _parse_instant(row.get("posting_signal"))
        return (0 if stamp is not None else 1, -(stamp.timestamp() if stamp else 0.0), str(row["url"]))

    ordered = sorted(merged.values(), key=sort_key)
    return ordered[:MAX_SNAPSHOT_ITEMS]


def build_review_snapshot(
    report: dict[str, object],
    *,
    now: datetime | None = None,
    prior_items: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Extract normalized review-only leads from a manual search report."""
    now = (now or _parse_instant(report.get("as_of")) or datetime.now(UTC)).astimezone(UTC)
    mode = str(report.get("mode") or "unknown")
    statuses: dict[str, str] = {}
    raw_items: list[dict[str, object]] = []

    if mode == "no_neon_review":
        providers = report.get("providers")
        if isinstance(providers, dict):
            for source, result in sorted(providers.items()):
                if not isinstance(result, dict):
                    continue
                statuses[source] = str(result.get("status") or "unknown")
                if source not in AGREED_PROVIDERS:
                    continue
                board = result.get("board") if isinstance(result.get("board"), str) else None
                for row in result.get("review_only") or []:
                    if isinstance(row, dict):
                        raw_items.append({**row, "provider": source, "board": board})
    elif mode == "supplemental_board_review":
        boards = report.get("boards")
        if isinstance(boards, list):
            for row in boards:
                if not isinstance(row, dict):
                    continue
                board = row.get("board") if isinstance(row.get("board"), str) else None
                source = board.split(":", 1)[0].casefold() if board and ":" in board else ""
                if source:
                    statuses[board or source] = str(row.get("status") or "unknown")
                if source not in AGREED_PROVIDERS:
                    continue
                for lead in row.get("review_only") or []:
                    if isinstance(lead, dict):
                        raw_items.append({**lead, "provider": source, "board": board})
    elif mode == "isolated_known_board_review":
        boards = report.get("boards")
        if isinstance(boards, list):
            for row in boards:
                if not isinstance(row, dict):
                    continue
                board = row.get("board") if isinstance(row.get("board"), str) else None
                source = board.split(":", 1)[0].casefold() if board and ":" in board else ""
                if board:
                    statuses[board] = str(row.get("status") or "unknown")
                if source not in AGREED_PROVIDERS:
                    continue
                for lead in row.get("review_only") or []:
                    if isinstance(lead, dict):
                        raw_items.append({**lead, "provider": source, "board": board})

    items = merge_review_items(list(prior_items or ()), raw_items, now=now)
    return {
        "version": 1,
        "mode": mode,
        "observed_at": now.isoformat(),
        "review_only": True,
        "links_published": 0,
        "delivery_history_checked": False,
        "provider_statuses": statuses,
        "items": items,
    }


def _decode_key(raw_key: str) -> bytes:
    cleaned = raw_key.strip()
    if not cleaned:
        raise ValueError("Missing JOBSIFT_PROVISIONING_KEY")
    try:
        padded = cleaned + "=" * (-len(cleaned) % 4)
        key = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid JOBSIFT_PROVISIONING_KEY") from exc
    if len(key) != 32:
        raise ValueError("Invalid JOBSIFT_PROVISIONING_KEY")
    return key


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def seal_review_snapshot(snapshot: dict[str, object], raw_key: str) -> str:
    """Encrypt a review-only snapshot with JobSift's v1 AES-256-GCM envelope."""
    if snapshot.get("review_only") is not True or snapshot.get("links_published") != 0:
        raise ValueError("Only non-deliverable review snapshots may be sealed.")
    key = _decode_key(raw_key)
    iv = os.urandom(12)
    plaintext = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    encrypted = AESGCM(key).encrypt(iv, plaintext, None)
    ciphertext, tag = encrypted[:-16], encrypted[-16:]
    envelope = ".".join(("v1", _b64url(iv), _b64url(ciphertext), _b64url(tag)))
    if len(envelope) > MAX_SEALED_BYTES:
        raise ValueError("Sealed review snapshot exceeds size cap.")
    return envelope


def open_review_snapshot(envelope: str, raw_key: str) -> dict[str, object]:
    """Decrypt and verify a sealed review-only snapshot."""
    if not isinstance(envelope, str) or len(envelope) > MAX_SEALED_BYTES:
        raise ValueError("Invalid sealed review snapshot.")
    parts = envelope.strip().split(".")
    if len(parts) != 4 or parts[0] != "v1":
        raise ValueError("Unsupported sealed review snapshot version.")
    key = _decode_key(raw_key)
    try:
        iv, ciphertext, tag = (
            base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in parts[1:]
        )
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid sealed review encoding.") from exc
    if len(iv) != 12 or len(tag) != 16:
        raise ValueError("Invalid sealed review envelope lengths.")
    try:
        plaintext = AESGCM(key).decrypt(iv, ciphertext + tag, None)
    except InvalidTag as exc:
        raise ValueError("Sealed review authentication failed.") from exc
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1 or data.get("review_only") is not True:
        raise ValueError("Invalid review snapshot payload.")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    seal = sub.add_parser("seal", help="Emit an encrypted snapshot line from a report JSON file.")
    seal.add_argument("report", type=Path)
    args = parser.parse_args()

    raw_key = os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip()
    if not raw_key:
        print("Review links were not sealed (JOBSIFT_PROVISIONING_KEY is unset).", file=sys.stderr)
        return
    report = json.loads(args.report.read_text(encoding="utf-8"))
    snapshot = build_review_snapshot(report)
    envelope = seal_review_snapshot(snapshot, raw_key)
    print(f"{SEALED_MARKER}{envelope}")
    print(
        f"Sealed {len(snapshot['items'])} review-only lead(s) for the private Review page.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
