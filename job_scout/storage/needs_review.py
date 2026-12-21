"""Durable, owner-only storage for unverified Needs Review source leads.

This store is strictly separate from delivery tables (`jobs`, `job_matches`,
`exports`, `daily_batches`). Schema initialization is lazy on
`NeedsReviewStore` so existing core `SQLiteRepository` schema checks stay
unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from job_scout.history import source_identity
from job_scout.storage.sqlite import SQLiteRepository

REVIEW_WINDOW = timedelta(hours=72)
MAX_REVIEW_ROWS_PER_PROVIDER = 100
MAX_SNAPSHOT_ITEMS = 500
MAX_DURABLE_ITEMS = 2000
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

SCHEMA = """
CREATE TABLE IF NOT EXISTS needs_review_runs (
  owner_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  mode TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  provider_statuses_json TEXT NOT NULL,
  lead_count INTEGER NOT NULL CHECK(lead_count >= 0),
  recorded_at TEXT NOT NULL,
  PRIMARY KEY(owner_id, run_id)
);
CREATE TABLE IF NOT EXISTS needs_review_leads (
  owner_id TEXT NOT NULL,
  lead_key TEXT NOT NULL,
  provider TEXT NOT NULL CHECK(provider IN (
    'greenhouse','ashby','lever','smartrecruiters','workday','workable',
    'personio','teamtailor','recruitee','pinpoint','breezy','gem'
  )),
  board TEXT,
  title TEXT NOT NULL,
  url TEXT NOT NULL,
  posting_signal TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  review_reason TEXT NOT NULL,
  seen_count INTEGER NOT NULL CHECK(seen_count >= 1),
  last_run_id TEXT NOT NULL,
  delivery_disposition TEXT NOT NULL CHECK(delivery_disposition = 'unverified_review_only'),
  delivery_eligible INTEGER NOT NULL CHECK(delivery_eligible = 0),
  first_publication_verified INTEGER NOT NULL CHECK(first_publication_verified = 0),
  status TEXT NOT NULL CHECK(status = 'needs_review'),
  PRIMARY KEY(owner_id, lead_key)
);
CREATE INDEX IF NOT EXISTS ix_needs_review_leads_owner_seen
  ON needs_review_leads(owner_id, last_seen_at DESC, lead_key ASC);
"""


def clean_review_url(value: object) -> str | None:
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


def parse_review_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def clean_review_text(value: object, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > max_len:
        return None
    return text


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


def normalize_review_row(
    provider: str,
    board: str | None,
    raw: object,
    *,
    now: datetime,
    existing_first_seen: datetime | None = None,
    drop_expired: bool = True,
) -> dict[str, object] | None:
    if provider not in AGREED_PROVIDERS or not isinstance(raw, dict):
        return None
    if raw.get("first_publication_verified") is True or raw.get("delivery_eligible") is True:
        return None
    if raw.get("status") not in {None, "needs_review"}:
        return None
    if raw.get("delivery_disposition") not in {None, "unverified_review_only"}:
        return None
    url = clean_review_url(raw.get("url"))
    title = clean_review_text(raw.get("title"), 300)
    if url is None or title is None:
        return None
    posting_signal = None
    raw_signal = raw.get("posting_signal")
    if raw_signal is not None:
        stamp = parse_review_instant(raw_signal)
        if stamp is None or stamp > now:
            return None
        if drop_expired and stamp < now - REVIEW_WINDOW:
            return None
        posting_signal = stamp.isoformat()
    first_seen = parse_review_instant(raw.get("first_seen_at")) or existing_first_seen or now
    if first_seen > now:
        return None
    if drop_expired and posting_signal is None and first_seen < now - REVIEW_WINDOW:
        return None
    last_seen = parse_review_instant(raw.get("last_seen_at")) or now
    last_seen = min(last_seen, now)
    reason = clean_review_text(
        raw.get("review_reason") or raw.get("match_signal") or raw.get("posting_signal_source"),
        120,
    ) or "needs_review"
    board_text = clean_review_text(board, 250) if board is not None else None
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


def _require_owner(owner_id: str) -> str:
    cleaned = owner_id.strip() if isinstance(owner_id, str) else ""
    if not cleaned or len(cleaned) > 120:
        raise ValueError("owner_id is required")
    return cleaned


def _require_run(run_id: str) -> str:
    cleaned = run_id.strip() if isinstance(run_id, str) else ""
    if not cleaned or len(cleaned) > 120:
        raise ValueError("run_id is required")
    return cleaned


def _require_aware(value: datetime, label: str) -> datetime:
    if value.utcoffset() is None:
        raise ValueError(f"{label} requires an explicit timezone")
    return value.astimezone(UTC)


def _is_expired(posting_signal: str | None, first_seen_at: str, now: datetime) -> bool:
    ref = parse_review_instant(posting_signal) if posting_signal else parse_review_instant(first_seen_at)
    if ref is None:
        return True
    return ref < now - REVIEW_WINDOW


class NeedsReviewStore:
    """Owner-scoped durable history for unverified review-only source leads."""

    def __init__(self, repository: SQLiteRepository) -> None:
        self.repository = repository
        with repository.connect() as connection:
            connection.executescript(SCHEMA)

    def record_snapshot(
        self,
        owner_id: str,
        run_id: str,
        snapshot: dict[str, object],
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        owner = _require_owner(owner_id)
        run = _require_run(run_id)
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("review_only") is not True
            or snapshot.get("links_published") != 0
        ):
            raise ValueError("Only non-deliverable review snapshots may be stored.")
        evaluated_at = _require_aware(
            now or parse_review_instant(snapshot.get("observed_at")) or datetime.now(UTC),
            "now",
        )
        observed_at = min(
            parse_review_instant(snapshot.get("observed_at")) or evaluated_at,
            evaluated_at,
        )
        mode = clean_review_text(snapshot.get("mode"), 80) or "unknown"
        statuses: dict[str, str] = {}
        raw_statuses = snapshot.get("provider_statuses")
        if isinstance(raw_statuses, dict):
            for key, value in raw_statuses.items():
                k = clean_review_text(key, 160)
                v = clean_review_text(value, 80)
                if k and v:
                    statuses[k] = v
        raw_items = snapshot.get("items")
        if not isinstance(raw_items, list):
            raise TypeError("Review snapshot items must be a list.")

        deduped: dict[str, dict[str, object]] = {}
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            provider = raw.get("provider")
            if not isinstance(provider, str) or provider not in AGREED_PROVIDERS:
                continue
            board = raw.get("board") if isinstance(raw.get("board"), str) else None
            prior = None
            url = clean_review_url(raw.get("url"))
            if url is not None:
                prior = deduped.get(canonical_lead_key(provider, url))
            prior_first = parse_review_instant(prior.get("first_seen_at")) if prior else None
            item = normalize_review_row(
                provider,
                board,
                raw,
                now=evaluated_at,
                existing_first_seen=prior_first,
                drop_expired=False,
            )
            if item is None:
                continue
            key = str(item["id"])
            if prior is not None:
                prior_last = parse_review_instant(prior["last_seen_at"]) or evaluated_at
                item_last = parse_review_instant(item["last_seen_at"]) or evaluated_at
                item_first = parse_review_instant(item["first_seen_at"]) or evaluated_at
                kept_first = min(prior_first, item_first) if prior_first else item_first
                prior_signal = parse_review_instant(prior.get("posting_signal"))
                item_signal = parse_review_instant(item.get("posting_signal"))
                kept_signal = prior_signal
                if item_signal is not None and (kept_signal is None or item_signal < kept_signal):
                    kept_signal = item_signal
                chosen = item if item_last >= prior_last else prior
                merged = dict(chosen)
                merged["first_seen_at"] = kept_first.isoformat()
                merged["last_seen_at"] = max(prior_last, item_last).isoformat()
                merged["posting_signal"] = kept_signal.isoformat() if kept_signal else None
                deduped[key] = merged
            else:
                deduped[key] = item

        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_run = connection.execute(
                "SELECT 1 FROM needs_review_runs WHERE owner_id=? AND run_id=?",
                (owner, run),
            ).fetchone()
            if existing_run is not None:
                total = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM needs_review_leads WHERE owner_id=?",
                        (owner,),
                    ).fetchone()[0]
                )
                return {
                    "run_id": run,
                    "replayed": True,
                    "inserted": 0,
                    "updated": 0,
                    "total_for_owner": total,
                }

            inserted = 0
            updated = 0
            for key in sorted(deduped):
                item = deduped[key]
                row = connection.execute(
                    "SELECT board, title, url, posting_signal, first_seen_at, last_seen_at, "
                    "review_reason, seen_count FROM needs_review_leads "
                    "WHERE owner_id=? AND lead_key=?",
                    (owner, key),
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO needs_review_leads ("
                        "owner_id, lead_key, provider, board, title, url, posting_signal, "
                        "first_seen_at, last_seen_at, review_reason, seen_count, last_run_id, "
                        "delivery_disposition, delivery_eligible, first_publication_verified, status"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'unverified_review_only', 0, 0, 'needs_review')",
                        (
                            owner,
                            key,
                            str(item["provider"]),
                            item["board"],
                            str(item["title"]),
                            str(item["url"]),
                            item["posting_signal"],
                            str(item["first_seen_at"]),
                            str(item["last_seen_at"]),
                            str(item["review_reason"]),
                            run,
                        ),
                    )
                    inserted += 1
                else:
                    prior_first = parse_review_instant(row[4]) or evaluated_at
                    item_first = parse_review_instant(item["first_seen_at"]) or evaluated_at
                    kept_first = min(prior_first, item_first).isoformat()
                    prior_last = parse_review_instant(row[5]) or evaluated_at
                    item_last = parse_review_instant(item["last_seen_at"]) or evaluated_at
                    kept_last = max(prior_last, item_last).isoformat()
                    prior_signal = parse_review_instant(row[3])
                    item_signal = parse_review_instant(item.get("posting_signal"))
                    if prior_signal and (item_signal is None or prior_signal <= item_signal):
                        kept_signal = prior_signal.isoformat()
                    elif item_signal is not None:
                        kept_signal = item_signal.isoformat()
                    else:
                        kept_signal = None
                    if item_last >= prior_last:
                        kept_board = item["board"] if item["board"] is not None else row[0]
                        kept_title = str(item["title"])
                        kept_url = str(item["url"])
                        kept_reason = str(item["review_reason"])
                    else:
                        kept_board = row[0]
                        kept_title = str(row[1])
                        kept_url = str(row[2])
                        kept_reason = str(row[6])
                    connection.execute(
                        "UPDATE needs_review_leads SET "
                        "board=?, title=?, url=?, posting_signal=?, first_seen_at=?, "
                        "last_seen_at=?, review_reason=?, seen_count=?, last_run_id=? "
                        "WHERE owner_id=? AND lead_key=?",
                        (
                            kept_board,
                            kept_title,
                            kept_url,
                            kept_signal,
                            kept_first,
                            kept_last,
                            kept_reason,
                            int(row[7]) + 1,
                            run,
                            owner,
                            key,
                        ),
                    )
                    updated += 1

            connection.execute(
                "INSERT INTO needs_review_runs ("
                "owner_id, run_id, mode, observed_at, provider_statuses_json, lead_count, recorded_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    owner,
                    run,
                    mode,
                    observed_at.isoformat(),
                    json.dumps(statuses, sort_keys=True, separators=(",", ":")),
                    len(deduped),
                    evaluated_at.isoformat(),
                ),
            )
            total = int(
                connection.execute(
                    "SELECT COUNT(*) FROM needs_review_leads WHERE owner_id=?",
                    (owner,),
                ).fetchone()[0]
            )
            return {
                "run_id": run,
                "replayed": False,
                "inserted": inserted,
                "updated": updated,
                "total_for_owner": total,
            }

    def list_leads(
        self,
        owner_id: str,
        *,
        now: datetime | None = None,
        include_expired: bool = True,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, object]:
        owner = _require_owner(owner_id)
        evaluated_at = _require_aware(now or datetime.now(UTC), "now")
        if type(limit) is not int or not 1 <= limit <= MAX_DURABLE_ITEMS:
            raise ValueError("limit must be between 1 and 2000")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be non-negative")

        with self.repository.connect() as connection:
            run_rows = connection.execute(
                "SELECT observed_at, provider_statuses_json FROM needs_review_runs "
                "WHERE owner_id=? ORDER BY observed_at ASC, recorded_at ASC, run_id ASC",
                (owner,),
            ).fetchall()
            lead_rows = connection.execute(
                "SELECT lead_key, provider, board, title, url, posting_signal, "
                "first_seen_at, last_seen_at, review_reason, seen_count "
                "FROM needs_review_leads WHERE owner_id=?",
                (owner,),
            ).fetchall()

        provider_statuses: dict[str, str] = {}
        latest_observed: str | None = None
        for obs, statuses_json in run_rows:
            latest_observed = str(obs)
            try:
                parsed_statuses = json.loads(str(statuses_json))
            except ValueError:
                parsed_statuses = {}
            if isinstance(parsed_statuses, dict):
                for key, value in parsed_statuses.items():
                    if isinstance(key, str) and isinstance(value, str):
                        provider_statuses[key] = value

        items: list[dict[str, object]] = []
        active_count = 0
        expired_count = 0
        for row in lead_rows:
            posting_signal = str(row[5]) if row[5] is not None else None
            first_seen_at = str(row[6])
            expired = _is_expired(posting_signal, first_seen_at, evaluated_at)
            if expired:
                expired_count += 1
                if not include_expired:
                    continue
            else:
                active_count += 1
            items.append({
                "id": str(row[0]),
                "provider": str(row[1]),
                "board": str(row[2]) if row[2] is not None else None,
                "title": str(row[3]),
                "url": str(row[4]),
                "posting_signal": posting_signal,
                "first_seen_at": first_seen_at,
                "last_seen_at": str(row[7]),
                "review_reason": str(row[8]),
                "seen_count": int(row[9]),
                "expired": expired,
                "delivery_disposition": "unverified_review_only",
                "delivery_eligible": False,
                "first_publication_verified": False,
                "status": "needs_review",
            })

        def sort_key(item: dict[str, object]) -> tuple[int, int, float, str]:
            signal = parse_review_instant(item.get("posting_signal"))
            fallback = parse_review_instant(item.get("last_seen_at"))
            stamp = signal or fallback
            return (
                1 if item["expired"] else 0,
                0 if signal is not None else 1,
                -(stamp.timestamp() if stamp else 0.0),
                str(item["url"]),
            )

        items.sort(key=sort_key)
        page = items[offset : offset + limit]
        return {
            "storage_mode": "durable_private_store",
            "history_complete": True,
            "observed_at": latest_observed,
            "runs_recorded": len(run_rows),
            "total": active_count + expired_count,
            "active_count": active_count,
            "expired_count": expired_count,
            "provider_statuses": provider_statuses,
            "delivery_eligible": False,
            "items": page,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="Record a review-only snapshot JSON file.")
    ingest.add_argument("--db", type=Path, required=True)
    ingest.add_argument("--owner", required=True)
    ingest.add_argument("--run-id", required=True)
    ingest.add_argument("snapshot", type=Path)

    listing = sub.add_parser("list", help="List owner-scoped Needs Review leads as JSON.")
    listing.add_argument("--db", type=Path, required=True)
    listing.add_argument("--owner", required=True)
    listing.add_argument("--active-only", action="store_true")
    listing.add_argument("--limit", type=int, default=500)
    listing.add_argument("--offset", type=int, default=0)

    args = parser.parse_args()
    store = NeedsReviewStore(SQLiteRepository(args.db))
    if args.command == "ingest":
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        try:
            receipt = store.record_snapshot(args.owner, args.run_id, snapshot)
        except sqlite3.IntegrityError as exc:
            raise SystemExit(f"Invalid review snapshot: {exc}") from exc
        print(json.dumps(receipt, sort_keys=True))
    else:
        payload = store.list_leads(
            args.owner,
            include_expired=not args.active_only,
            limit=args.limit,
            offset=args.offset,
        )
        print(json.dumps(payload, sort_keys=True))


if __name__ == "__main__":
    main()
