"""Private, optional reuse of compact review feed rows, never delivery evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from job_scout.incremental_funnel import (
    BoardCheckpoint,
    IncrementalCheckpointStore,
    IncrementalFunnel,
    PostingCheckpointRecord,
    PostingSnapshot,
    digest_content,
)

_MAX_BYTES = 1_000_000
_MAX_AGE = timedelta(hours=24)
_ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{0,200}"\Z')
_SCOPE = "jobsift-private-review-feed-v1"


@dataclass(frozen=True)
class FeedRow:
    posting_id: str
    title: str
    url: str
    posting_signal: str | None
    fingerprint: str | None = None

    def snapshot(self) -> PostingSnapshot:
        # All feed dates here are ad signals, not authoritative publication tokens.
        return PostingSnapshot(
            self.posting_id, None,
            digest_content(self.title, self.url, self.posting_signal, self.fingerprint),
        )


@dataclass(frozen=True)
class FeedState:
    endpoint: str
    at: str
    etag: str | None
    rows: tuple[FeedRow, ...]


def _bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _time(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.utcoffset() is None:
        raise ValueError("missing checkpoint timezone")
    return dt.astimezone(UTC)


def etag_value(value: str | None) -> str | None:
    return value if isinstance(value, str) and _ETAG.fullmatch(value) else None


class ReviewFeedCheckpoint:
    """One bounded local file. No descriptions, credentials, or production state."""

    def __init__(self):
        self.states: dict[str, FeedState] = {}

    def previous(self, source: str, endpoint: str, now: datetime) -> FeedState | None:
        state = self.states.get(source)
        if state and state.endpoint == endpoint and timedelta(0) <= now - _time(state.at) <= _MAX_AGE:
            return state
        return None

    @staticmethod
    def funnel(source: str, endpoint: str, prior: FeedState | None) -> IncrementalFunnel:
        store = IncrementalCheckpointStore()
        if prior is not None:
            store.put(BoardCheckpoint(
                source, endpoint, etag=prior.etag,
                postings={row.posting_id: PostingCheckpointRecord(
                    pub=None, sig=row.snapshot().content_sha256, status="active",
                    first_seen=prior.at, last_seen=prior.at,
                ) for row in prior.rows},
            ))
        return IncrementalFunnel(store)

    def record(self, source, endpoint, rows, etag, now):
        self.states[source] = FeedState(endpoint, now.astimezone(UTC).isoformat(), etag_value(etag), rows)

    @classmethod
    def load(cls, path: Path, endpoints) -> ReviewFeedCheckpoint:
        result = cls()
        try:
            # A checkpoint is optional. Invalid or untrusted local evidence means a cold check.
            if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
                return result
            with path.open("rb") as handle:
                raw = handle.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                return result
            envelope = json.loads(raw)
            p = envelope["payload"]
            if envelope["sha256"] != hashlib.sha256(_bytes(p)).hexdigest() or p["format"] != _SCOPE:
                return result
            for source, state in p["feeds"].items():
                endpoint = endpoints.get(source)
                if not endpoint or state["endpoint"] != endpoint:
                    continue
                _time(state["at"])
                rows = tuple(FeedRow(**row) for row in state["rows"])
                if len(rows) > 500 or len({row.posting_id for row in rows}) != len(rows):
                    continue
                host = urlsplit(endpoint).netloc
                for row in rows:
                    link = urlsplit(row.url)
                    patterns = {
                        "personio": r"/job/[1-9][0-9]{0,19}",
                        "teamtailor": r"/jobs/[1-9][0-9]{0,19}-[a-z0-9][a-z0-9-]{0,220}",
                        "recruitee": r"/o/[a-z0-9][a-z0-9-]{0,149}",
                    }
                    if (not isinstance(row.title, str) or not 0 < len(row.title) <= 300
                        or not re.fullmatch(r"[1-9][0-9]{0,19}", row.posting_id)
                        or link.scheme != "https" or link.netloc != host
                        or link.query or link.fragment or not re.fullmatch(patterns[source], link.path)
                        or (row.fingerprint is not None and not re.fullmatch(r"[0-9a-f]{64}", row.fingerprint))
                        or (source == "personio" and row.posting_signal is not None)):
                        raise ValueError("invalid cached review row")
                    if row.posting_signal is not None:
                        _time(row.posting_signal)
                result.states[source] = FeedState(endpoint, state["at"], etag_value(state["etag"]), rows)
        except (AttributeError, KeyError, OSError, TypeError, UnicodeError, ValueError, OverflowError):
            return cls()
        return result

    def save(self, path: Path):
        payload = {"format": _SCOPE, "feeds": {k: asdict(v) for k, v in self.states.items()}}
        raw = _bytes({"sha256": hashlib.sha256(_bytes(payload)).hexdigest(), "payload": payload})
        if len(raw) > _MAX_BYTES:
            raise ValueError("private review feed checkpoint exceeds byte limit")
        if path.is_symlink() or path.exists():
            # An explicit checkpoint path must never replace another file.
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
                    raise ValueError("checkpoint is not a private regular file")
                with path.open("rb") as handle:
                    old = handle.read(_MAX_BYTES + 1)
                if len(old) > _MAX_BYTES or json.loads(old)["payload"]["format"] != _SCOPE:
                    raise ValueError("unrecognized checkpoint format")
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise ValueError("refusing to overwrite an unrelated or non-private review checkpoint path") from exc
        temp_name = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".review-feed-", delete=False) as handle:
                temp_name = handle.name
                handle.write(raw)
            os.replace(temp_name, path)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)
