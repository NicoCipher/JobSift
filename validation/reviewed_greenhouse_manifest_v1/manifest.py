"""Offline structure/integrity checks for a separately approved evidence manifest."""

from __future__ import annotations

import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html.parser import HTMLParser
from json import loads
from urllib.parse import urlsplit

from job_scout.offline_board_root_intake import intake_board_roots

_SCHEMA = "reviewed-greenhouse-manifest-v1"
_MAX_BOARDS = 50  # Parser bound only; not a grant of any logical checks.
_MAX_BYTES = 2 * 1024 * 1024
_MAX_AGE = timedelta(hours=48)
_DIGEST = re.compile(r"[a-f0-9]{64}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*")
_HOSTED_GLOBAL = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})
_VOID = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_INERT = frozenset({"script", "style", "template", "noscript", "textarea", "iframe", "xmp", "plaintext"})
_INLINE_HIDDEN = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important)?\s*(?:;|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ReviewedBoardEvidence:
    identity: str
    owner_page_url: str
    board_link: str
    witness_id: int
    valid_until: datetime


@dataclass(frozen=True)
class ReviewedManifest:
    manifest_sha256: str
    boards: tuple[ReviewedBoardEvidence, ...]
    valid_until: datetime


def _sha(value: object) -> bool:
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _json(raw: bytes):
    if type(raw) is not bytes or not 0 < len(raw) <= _MAX_BYTES:
        raise ValueError("missing or oversized original capture")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key in evidence")
            result[key] = value
        return result

    def no_constants(value):
        raise ValueError("non-finite JSON value in evidence")

    try:
        return loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=no_constants)
    except (UnicodeError, RecursionError) as error:
        raise ValueError("malformed evidence encoding") from error


def _fields(value, names: str, label: str) -> dict:
    if type(value) is not dict or value.keys() != set(names.split()):
        raise ValueError(f"unexpected or missing {label} fields")
    return value


def _utc(value, label: str) -> datetime:
    try:
        at = datetime.fromisoformat(value) if type(value) is str else value
        if isinstance(at, datetime) and at.utcoffset() is not None:
            return at.astimezone(UTC)
    except (OverflowError, ValueError, TypeError):
        pass
    raise ValueError(f"invalid {label} time")


def _https(value, label: str):
    if (
        type(value) is not str or not 0 < len(value) <= 2048 or not value.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 or c in "\\?#" for c in value)
    ):
        raise ValueError(f"invalid {label} URL")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not _HOST.fullmatch(parsed.netloc):
        raise ValueError(f"invalid {label} URL")
    return parsed


class _OwnerAnchors(HTMLParser):
    def __init__(self, link: str, *, tag: str = "a", attribute: str = "href"):
        super().__init__(convert_charrefs=True)
        self.link = link
        self.tag = tag
        self.attribute = attribute
        self.found = False
        self.stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        hidden = (
            "hidden" in values
            or (values.get("aria-hidden") or "").lower() == "true"
            or _INLINE_HIDDEN.search(values.get("style") or "") is not None
        )
        if (
            tag == self.tag and not hidden and not any(inert for _, inert in self.stack)
            and sum(name == self.attribute for name, _ in attrs) == 1
            and values.get(self.attribute) == self.link
        ):
            self.found = True
        if tag not in _VOID:
            if len(self.stack) >= 256:
                raise ValueError("owner HTML nesting is unverified")
            self.stack.append((tag, hidden or tag in _INERT))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_startendtag(self, tag, attrs):
        # An XHTML-style slash does not close non-void elements in HTML.
        self.handle_starttag(tag, attrs)


def _direct_owner_link(
    raw: bytes, link: str, *, tag: str = "a", attribute: str = "href",
) -> None:
    parser = _OwnerAnchors(link, tag=tag, attribute=attribute)
    try:
        parser.feed(raw.decode("utf-8"))
        parser.close()
    except (UnicodeError, RecursionError) as error:
        raise ValueError("malformed owner capture") from error
    if not parser.found:
        raise ValueError("direct owner link was not present in the captured HTML")


def _capture(value, label, expected_type, captures, *, reviewed_at, now):
    record = _fields(value, "url status content_type captured_at sha256", label)
    content_type = record["content_type"]
    if (
        type(record["status"]) is not int or record["status"] != 200
        or type(content_type) is not str
        or content_type.split(";", 1)[0].strip().lower() != expected_type
    ):
        raise ValueError(f"{label} capture is not a successful response of the required media type")
    if type(record["captured_at"]) is not str:
        raise ValueError(f"invalid {label} time")
    captured_at = _utc(record["captured_at"], label)
    if not captured_at <= reviewed_at <= now or not now - captured_at < _MAX_AGE:
        raise ValueError(f"{label} capture has expired or is outside the review")
    pin = record["sha256"]
    raw = captures.get(pin) if _sha(pin) else None
    if (
        type(raw) is not bytes or not 0 < len(raw) <= _MAX_BYTES
        or sha256(raw).hexdigest() != pin
    ):
        raise ValueError(f"original {label} capture is missing or has changed")
    try:
        return record["url"], raw, captured_at + _MAX_AGE
    except OverflowError as error:
        raise ValueError(f"invalid {label} expiry") from error


def _check_witness(raw: bytes, board: str, witness_id: int) -> None:
    parsed = _json(raw)
    jobs = parsed.get("jobs") if type(parsed) is dict else None
    if type(jobs) is not list:
        raise ValueError("feed witness is not from a job list")
    seen: set[int] = set()
    witness_url = None
    for job in jobs:
        identifier = job.get("id") if type(job) is dict else None
        if type(identifier) is not int or identifier <= 0 or identifier in seen:
            raise ValueError("feed witness IDs are missing or ambiguous")
        seen.add(identifier)
        if identifier == witness_id:
            witness_url = job.get("absolute_url")
    if witness_url is None:
        raise ValueError("feed witness is missing from the captured job list")
    url = _https(witness_url, "witness")
    if url.netloc not in _HOSTED_GLOBAL or url.path != f"/{board}/jobs/{witness_id}":
        raise ValueError("feed witness does not identify the exact hosted board and posting")


def validate_reviewed_manifest(
    raw: bytes,
    *,
    approved_manifest_sha256: str | None,
    captures: Mapping[str, bytes],
    existing_identities: AbstractSet[str],
    now: datetime,
) -> ReviewedManifest:
    """Validate pinned original evidence; never fetch, queue, probe or admit."""
    if (
        not _sha(approved_manifest_sha256) or type(raw) is not bytes
        or not 0 < len(raw) <= _MAX_BYTES or sha256(raw).hexdigest() != approved_manifest_sha256
    ):
        raise ValueError("independent approval of the exact manifest bytes is required")
    value = _fields(_json(raw), "schema reviewed_at boards", "manifest")
    if value["schema"] != _SCHEMA:
        raise ValueError("unexpected manifest schema")
    instant = _utc(now, "validation")
    if type(value["reviewed_at"]) is not str:
        raise ValueError("invalid review time")
    reviewed_at = _utc(value["reviewed_at"], "review")
    if not reviewed_at <= instant or instant - reviewed_at >= _MAX_AGE:
        raise ValueError("review has expired or is in the future")
    rows = value["boards"]
    if type(rows) is not list or not 1 <= len(rows) <= _MAX_BOARDS:
        raise ValueError("invalid cohort size")
    seen = {identity.casefold() for identity in existing_identities}
    accepted = []
    for item in rows:
        row = _fields(item, "root_url owner_host witness_id owner_page feed", "board")
        root_url = row["root_url"]
        _https(root_url, "board")
        parsed = intake_board_roots(
            [root_url], static_identities=frozenset(), admitted_identities=frozenset(),
        )
        if not parsed.seeds or parsed.seeds[0].root.instance != "global":
            raise ValueError("board must be an exact global Greenhouse root")
        root = parsed.seeds[0].root
        if root.source != "greenhouse":
            raise ValueError("board must be an exact global Greenhouse root")
        folded = root.registry_identity.casefold()
        if folded in seen:
            raise ValueError("known or repeated board identity")
        seen.add(folded)
        owner_url, owner_html, owner_expiry = _capture(
            row["owner_page"], "owner page", "text/html", captures,
            reviewed_at=reviewed_at, now=instant,
        )
        owner = _https(owner_url, "owner page")
        if (
            owner.netloc != row["owner_host"] or not owner.path.strip("/")
            or owner.netloc == "greenhouse.io" or owner.netloc.endswith(".greenhouse.io")
        ):
            raise ValueError("owner page is not on the approved employer authority")
        _direct_owner_link(owner_html, root_url)
        feed_url, feed_json, feed_expiry = _capture(
            row["feed"], "feed", "application/json", captures, reviewed_at=reviewed_at, now=instant,
        )
        if feed_url != f"https://boards-api.greenhouse.io/v1/boards/{root.token}/jobs":
            raise ValueError("feed URL is not the exact global board endpoint")
        witness = row["witness_id"]
        if type(witness) is not int or witness <= 0:
            raise ValueError("invalid witness ID")
        _check_witness(feed_json, root.token, witness)
        accepted.append(ReviewedBoardEvidence(
            root.registry_identity, owner_url, root_url, witness, min(owner_expiry, feed_expiry),
        ))
    assert approved_manifest_sha256 is not None
    return ReviewedManifest(
        approved_manifest_sha256,
        tuple(accepted),
        min(board.valid_until for board in accepted),
    )
