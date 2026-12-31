"""Shared incremental change-detection funnel and mandatory 12-ATS adapter contract.

Both discovery methods (Headcount Labs indexed jobs and direct employer checks)
feed JobSift's existing verification, Review, and delivery pipeline. This module
provides the single, Neon-free incremental change-detection layer for direct
employer checks across all 12 supported ATS adapters without adding a database,
scheduler, or parallel delivery system.

Durable cross-run state uses a compact, checksummed JSON checkpoint (matching the
#257 ``board_handoff`` artifact/cache pattern) holding only posting identities,
authoritative publication tokens, content digests, HTTP conditional validators
(ETag / Last-Modified), and active/closed flags — never full descriptions or HTML.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

TWELVE_ATS_PROVIDERS: tuple[str, ...] = (
    "greenhouse",
    "ashby",
    "lever",
    "workday",
    "smartrecruiters",
    "workable",
    "pinpoint",
    "breezy",
    "gem",
    "personio",
    "teamtailor",
    "recruitee",
)

ActivationTier = Literal["production_active", "canary_only", "review_only"]
FetchMode = Literal["index_only", "feed_xml", "board_json"]
StoragePolicy = Literal["delta_only", "review_only_no_production_write"]

CHECKPOINT_SCHEMA_VERSION = 2
DEFAULT_MAX_CHECKPOINT_BYTES = 16_000_000
# Exact defaults accepted by the original schema-v1 reader.
_POSTING_CHECKPOINT_DEFAULTS: dict[str, str | None] = {
    "pub": None, "sig": "", "status": "active", "first_seen": "", "last_seen": "",
    "rev": None, "highest_pub": None,
}
_VALID_ACTIVATION_TIERS = frozenset({"production_active", "canary_only", "review_only"})
_VALID_FETCH_MODES = frozenset({"index_only", "feed_xml", "board_json"})
_VALID_STORAGE_POLICIES = frozenset({"delta_only", "review_only_no_production_write"})


@dataclass(frozen=True)
class ATSAdapterContract:
    """Mandatory contract declaring how an ATS adapter enters the shared incremental funnel."""

    provider: str
    activation_tier: ActivationTier
    adapter_ref: str
    fetch_mode: FetchMode
    smallest_endpoint_template: str
    supports_conditional_http: bool
    supports_single_posting_detail: bool
    change_signal: str
    requires_board_fetch: bool
    storage_policy: StoragePolicy
    uses_shared_funnel: bool = True
    exception_note: str | None = None


ADAPTER_CONTRACTS: Mapping[str, ATSAdapterContract] = {
    "greenhouse": ATSAdapterContract(
        provider="greenhouse",
        activation_tier="production_active",
        adapter_ref="job_scout.collectors.greenhouse:GreenhouseCollector",
        fetch_mode="index_only",
        smallest_endpoint_template="https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=false",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="updated_at+indexed_identity; first_published for age",
        requires_board_fetch=False,
        storage_policy="delta_only",
    ),
    "smartrecruiters": ATSAdapterContract(
        provider="smartrecruiters",
        activation_tier="production_active",
        adapter_ref="job_scout.collectors.smartrecruiters:SmartRecruitersCollector",
        fetch_mode="index_only",
        smallest_endpoint_template="https://api.smartrecruiters.com/v1/companies/{board}/postings?destination=PUBLIC&limit=100",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="releasedDate",
        requires_board_fetch=False,
        storage_policy="delta_only",
    ),
    "workday": ATSAdapterContract(
        provider="workday",
        activation_tier="production_active",
        adapter_ref="job_scout.collectors.workday:WorkdayCollector",
        fetch_mode="index_only",
        smallest_endpoint_template="https://{host}/wday/cxs/{tenant}/{site}/jobs",
        supports_conditional_http=False,
        supports_single_posting_detail=True,
        change_signal="startDate",
        requires_board_fetch=False,
        storage_policy="delta_only",
        exception_note="CXS search uses POST JSON without standard ETag/304; compare paginated index locally outside Neon before fetching details.",
    ),
    "ashby": ATSAdapterContract(
        provider="ashby",
        activation_tier="production_active",
        adapter_ref="job_scout.collectors.ashby:AshbyCollector",
        fetch_mode="board_json",
        smallest_endpoint_template="https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=false",
        supports_conditional_http=True,
        supports_single_posting_detail=False,
        change_signal="publishedAt",
        requires_board_fetch=True,
        storage_policy="delta_only",
        exception_note="Ashby exposes a board-level posting API only (no single-posting detail or change-feed endpoint); fetch smallest board JSON and diff locally outside Neon.",
    ),
    "lever": ATSAdapterContract(
        provider="lever",
        activation_tier="production_active",
        adapter_ref="job_scout.collectors.lever:LeverCollector",
        fetch_mode="board_json",
        smallest_endpoint_template="https://api.lever.co/v0/postings/{site}?mode=json",
        supports_conditional_http=True,
        supports_single_posting_detail=False,
        change_signal="createdAt",
        requires_board_fetch=True,
        storage_policy="delta_only",
        exception_note="Lever exposes paginated board listings without a lightweight change feed; honor conditional HTTP when served and diff locally outside Neon.",
    ),
    "workable": ATSAdapterContract(
        provider="workable",
        activation_tier="canary_only",
        adapter_ref="job_scout.collectors.workable:WorkableCollector",
        fetch_mode="index_only",
        smallest_endpoint_template="https://apply.workable.com/api/v1/widget/accounts/{board}",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="published_on+detail.published",
        requires_board_fetch=False,
        storage_policy="delta_only",
    ),
    "pinpoint": ATSAdapterContract(
        provider="pinpoint",
        activation_tier="review_only",
        adapter_ref="job_scout.collectors.pinpoint:PinpointCollector",
        fetch_mode="board_json",
        smallest_endpoint_template="https://{board}.pinpointhq.com/postings.json",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="latest_opening_date",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Pinpoint serves a full postings.json index per board; diff identities and opening dates locally outside Neon before fetching detail pages.",
    ),
    "breezy": ATSAdapterContract(
        provider="breezy",
        activation_tier="review_only",
        adapter_ref="job_scout.collectors.breezy:BreezyCollector",
        fetch_mode="board_json",
        smallest_endpoint_template="https://{board}.breezy.hr/json",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="observed_job_page_posting_date",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Breezy serves a full /json board list without a delta feed; diff locally outside Neon and fetch posting pages only for new/republished IDs.",
    ),
    "gem": ATSAdapterContract(
        provider="gem",
        activation_tier="review_only",
        adapter_ref="validation.gem_job_board_v1.review:GemReviewCollector",
        fetch_mode="board_json",
        smallest_endpoint_template="https://api.gem.com/job_board/v0/{board}/job_posts",
        supports_conditional_http=True,
        supports_single_posting_detail=True,
        change_signal="first_post_published_at",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Gem serves board-level job_posts without a change cursor; diff IDs and first_post_published_at locally outside Neon before detail reads.",
    ),
    "personio": ATSAdapterContract(
        provider="personio",
        activation_tier="review_only",
        adapter_ref="validation.personio_public_feed_v1.review:review_personio_feed",
        fetch_mode="feed_xml",
        smallest_endpoint_template="https://{board}.jobs.personio.{zone}/xml?language=en",
        supports_conditional_http=True,
        supports_single_posting_detail=False,
        change_signal="createdAt",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Personio exposes one XML board feed without per-posting endpoints; use conditional GET when supported and diff locally outside Neon.",
    ),
    "teamtailor": ATSAdapterContract(
        provider="teamtailor",
        activation_tier="review_only",
        adapter_ref="validation.teamtailor_rss_v1.review:parse_feed",
        fetch_mode="feed_xml",
        smallest_endpoint_template="https://{host}/jobs.rss",
        supports_conditional_http=True,
        supports_single_posting_detail=False,
        change_signal="pubDate",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Teamtailor exposes a board-level RSS feed without a change cursor; use conditional GET when supported and diff locally outside Neon.",
    ),
    "recruitee": ATSAdapterContract(
        provider="recruitee",
        activation_tier="review_only",
        adapter_ref="validation.no_neon_discovery.europe:_tellent_offers",
        fetch_mode="feed_xml",
        smallest_endpoint_template="https://{host}/api/feeds/offers.xml",
        supports_conditional_http=True,
        supports_single_posting_detail=False,
        change_signal="published_at",
        requires_board_fetch=True,
        storage_policy="review_only_no_production_write",
        exception_note="Recruitee exposes a board-level XML offers feed without a change cursor; use conditional GET when supported and diff locally outside Neon.",
    ),
}


def validate_adapter_contracts(
    registered_providers: Iterable[str],
    *,
    contracts: Mapping[str, ATSAdapterContract] = ADAPTER_CONTRACTS,
) -> list[str]:
    """Fail loudly if any registered ATS bypasses the shared incremental funnel contract."""
    errors: list[str] = []
    registered = sorted({p.strip().casefold() for p in registered_providers if p.strip()})
    for provider in registered:
        contract = contracts.get(provider)
        if contract is None:
            errors.append(f"unregistered adapter contract: {provider}")
            continue
        if contract.provider != provider:
            errors.append(f"contract key/provider mismatch: {provider} != {contract.provider}")
        if not contract.uses_shared_funnel:
            errors.append(f"adapter bypasses shared incremental funnel: {provider}")
        if contract.activation_tier not in _VALID_ACTIVATION_TIERS:
            errors.append(f"invalid activation_tier for {provider}: {contract.activation_tier}")
        if contract.fetch_mode not in _VALID_FETCH_MODES:
            errors.append(f"invalid fetch_mode for {provider}: {contract.fetch_mode}")
        if contract.storage_policy not in _VALID_STORAGE_POLICIES:
            errors.append(f"invalid storage_policy for {provider}: {contract.storage_policy}")
        if contract.activation_tier == "review_only" and contract.storage_policy != "review_only_no_production_write":
            errors.append(f"review_only provider cannot write production storage: {provider}")
        if not contract.change_signal.strip():
            errors.append(f"missing authoritative change_signal for {provider}")
        if not contract.smallest_endpoint_template.startswith("https://"):
            errors.append(f"endpoint must be HTTPS for {provider}")
        if (contract.requires_board_fetch or not contract.supports_single_posting_detail) and not (
            contract.exception_note and contract.exception_note.strip()
        ):
            errors.append(f"missing explicit exception_note for board-level provider: {provider}")
    if errors:
        raise ValueError("ATS adapter contract validation failed: " + "; ".join(errors))
    return registered


def discover_registered_providers(repo_root: Path = Path(".")) -> set[str]:
    """Discover all ATS providers registered across collectors, review modules, and active registry."""
    found: set[str] = set()
    collectors_dir = repo_root / "job_scout" / "collectors"
    if collectors_dir.is_dir():
        for path in collectors_dir.glob("*.py"):
            if path.name in {"__init__.py", "base.py"}:
                continue
            text = path.read_text(encoding="utf-8")
            match = re.search(r'^\s*source\s*=\s*"([a-z0-9_]+)"', text, re.MULTILINE)
            if match:
                found.add(match.group(1))
    gem_review = repo_root / "validation" / "gem_job_board_v1" / "review.py"
    if gem_review.exists():
        text = gem_review.read_text(encoding="utf-8")
        match = re.search(r'^\s*source\s*=\s*"([a-z0-9_]+)"', text, re.MULTILINE)
        if match:
            found.add(match.group(1))
    europe_py = repo_root / "validation" / "no_neon_discovery" / "europe.py"
    if europe_py.exists():
        text = europe_py.read_text(encoding="utf-8")
        match = re.search(r"EUROPE_PROVIDERS\s*=\s*\(([^)]+)\)", text)
        if match:
            for name in re.findall(r'"([a-z0-9_]+)"', match.group(1)):
                found.add(name)
    reg_path = repo_root / "config" / "source_registries" / "production_active_v1.json"
    if reg_path.exists():
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        for source in (data.get("target_counts_by_source") or {}):
            found.add(str(source).casefold())
    return found


CONDITIONAL_BOARD_SOURCES = frozenset({"ashby", "lever"})


def strong_board_etag(value: object) -> str | None:
    # One strong ETag only. Never send persisted control characters, weak
    # validators, comma-joined values or a wildcard as a conditional request.
    if (
        isinstance(value, str) and 2 <= len(value) <= 256
        and value.startswith('"') and value.endswith('"')
        and all(33 <= ord(ch) <= 126 and ch not in {'"', ','} for ch in value[1:-1])
    ):
        return value
    return None


def matches_board_not_modified(response: httpx.Response, url: httpx.URL, etag: str | None) -> bool:
    return bool(
        strong_board_etag(etag) and response.status_code == 304
        and not response.content and not response.history
        and response.url == url and response.request.method == "GET"
        and response.request.headers.get("if-none-match") == etag
        and response.headers.get("etag") == etag
    )


def digest_content(*parts: str | None) -> str:
    """Compute a compact SHA-256 content signature locally (never storing raw descriptions)."""
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update((part or "").encode("utf-8", errors="ignore"))
        hasher.update(b"\x1f")
    return hasher.hexdigest()[:16]


def greenhouse_index_revision(
    updated_at: datetime | None, title: str, location: str | None, url: str,
) -> str | None:
    """An edit signal only: never use Greenhouse updated_at as publication proof."""
    if updated_at is None or updated_at.utcoffset() is None:
        return None
    return digest_content(updated_at.astimezone(UTC).isoformat(), title, location, url)


def select_index_details(
    provider: str, revisions: Mapping[str, str | None], retained: Mapping[str, str],
) -> tuple[list[str], dict[str, str]]:
    """Use only matching, nonempty provider signals as positive retention evidence."""
    validate_adapter_contracts((provider,))
    if not ADAPTER_CONTRACTS[provider].supports_single_posting_detail:
        raise ValueError(f"{provider} has no single-posting incremental route")
    unchanged = {pid: token for pid, token in revisions.items() if token and retained.get(pid) == token}
    return [pid for pid in revisions if pid not in unchanged], unchanged


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _board_key(provider: str, board_id: str) -> str:
    return f"{provider.strip().casefold()}:{board_id.strip().casefold()}"


@dataclass(frozen=True)
class PostingSnapshot:
    """Minimal identity + publication evidence extracted locally outside Neon."""

    posting_id: str
    publication_token: str | None
    content_sha256: str
    title: str | None = None
    source_url: str | None = None
    payload_bytes: int = 0
    provider_revision: str | None = None


@dataclass(frozen=True)
class PostingCheckpointRecord:
    """Compact durable state stored per posting (zero descriptions or HTML).

    pub is the latest observed publication evidence, including absence or
    correction. highest_pub remembers a prior newer proven timestamp only
    when needed to avoid classifying its reappearance as a genuine repost.
    """

    pub: str | None
    sig: str
    status: Literal["active", "closed"]
    first_seen: str
    last_seen: str
    rev: str | None = None
    highest_pub: str | None = None


@dataclass(frozen=True)
class BoardCheckpoint:
    """Compact durable state stored per employer board."""

    provider: str
    board_id: str
    etag: str | None = None
    last_modified: str | None = None
    index_sha256: str | None = None
    last_checked_at: str | None = None
    last_complete_at: str | None = None
    planning_seeded_at: str | None = None
    last_full_payload_at: str | None = None
    last_lightweight_pub_miss_at: str | None = None
    last_lightweight_detail_shape_miss_at: str | None = None
    postings: dict[str, PostingCheckpointRecord] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "board_id": self.board_id,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "index_sha256": self.index_sha256,
            "last_checked_at": self.last_checked_at,
            "last_complete_at": self.last_complete_at,
            "planning_seeded_at": self.planning_seeded_at,
            "last_full_payload_at": self.last_full_payload_at,
            **(
                {"last_lightweight_pub_miss_at": self.last_lightweight_pub_miss_at}
                if self.last_lightweight_pub_miss_at is not None else {}
            ),
            **(
                {"last_lightweight_detail_shape_miss_at": self.last_lightweight_detail_shape_miss_at}
                if self.last_lightweight_detail_shape_miss_at is not None else {}
            ),
            "postings": {
                pid: {
                    key: value for key, value in asdict(rec).items()
                    # The schema-v1 reader already supplies these exact defaults.
                    # Most historical tombstones have neither pub nor sig; avoid
                    # writing those redundant fields for every posting. Keep all
                    # IDs and non-default evidence, including closed status and
                    # highest proven publication time, for backward-compatible replay.
                    if value != _POSTING_CHECKPOINT_DEFAULTS[key]
                }
                for pid, rec in sorted(self.postings.items())
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoardCheckpoint:
        postings = {
            pid: PostingCheckpointRecord(
                pub=rec.get("pub"),
                sig=str(rec.get("sig") or ""),
                status="closed" if rec.get("status") == "closed" else "active",
                first_seen=str(rec.get("first_seen") or ""),
                last_seen=str(rec.get("last_seen") or ""),
                rev=rec.get("rev"),
                highest_pub=rec.get("highest_pub"),
            )
            for pid, rec in (data.get("postings") or {}).items()
            if isinstance(rec, dict)
        }
        return cls(
            provider=str(data["provider"]),
            board_id=str(data["board_id"]),
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            index_sha256=data.get("index_sha256"),
            last_checked_at=data.get("last_checked_at"),
            last_complete_at=data.get("last_complete_at"),
            planning_seeded_at=data.get("planning_seeded_at"),
            last_full_payload_at=data.get("last_full_payload_at"),
            last_lightweight_pub_miss_at=data.get("last_lightweight_pub_miss_at"),
            last_lightweight_detail_shape_miss_at=data.get("last_lightweight_detail_shape_miss_at"),
            postings=postings,
        )


def _compact_checkpoint_board(board: BoardCheckpoint) -> dict[str, Any]:
    """Losslessly share repeated timestamp strings within each board."""
    dates = sorted({
        value for rec in board.postings.values()
        for value in (rec.pub, rec.first_seen, rec.last_seen, rec.highest_pub)
        if value
    })
    indices = {value: i for i, value in enumerate(dates)}

    def timestamp(value: str | None) -> int | str | None:
        return indices[value] if value else value

    compact = board.to_dict()
    compact["timestamps"] = dates
    postings: dict[str, list[Any]] = {}
    for pid, rec in sorted(board.postings.items()):
        row = [
            timestamp(rec.pub), rec.sig, int(rec.status == "closed"),
            timestamp(rec.first_seen), timestamp(rec.last_seen),
            rec.rev, timestamp(rec.highest_pub),
        ]
        while row[-1] is None and len(row) > 5:
            row.pop()
        postings[pid] = row
    compact["postings"] = postings
    return compact


def _expand_checkpoint_board(data: dict[str, Any]) -> BoardCheckpoint:
    """Decode schema v2 strictly; malformed references must never erase history."""
    dates = data.get("timestamps")
    postings = data.get("postings")
    if not isinstance(dates, list) or any(type(value) is not str or not value for value in dates):
        raise ValueError("checkpoint timestamp table is malformed")
    if len(set(dates)) != len(dates) or not isinstance(postings, dict):
        raise ValueError("checkpoint compact postings are malformed")

    def timestamp(value: Any, *, optional: bool) -> str | None:
        if type(value) is int and 0 <= value < len(dates):
            return dates[value]
        if value == "" or (value is None and optional):
            return value
        raise ValueError("checkpoint timestamp reference is malformed")

    expanded: dict[str, Any] = {}
    for pid, row in postings.items():
        if (
            not isinstance(row, list) or not 5 <= len(row) <= 7
            or type(row[1]) is not str or type(row[2]) is not int or row[2] not in (0, 1)
            or (len(row) >= 6 and row[5] is not None and type(row[5]) is not str)
        ):
            raise ValueError("checkpoint compact posting is malformed")
        expanded[pid] = {
            "pub": timestamp(row[0], optional=True),
            "sig": row[1], "status": "closed" if row[2] else "active",
            "first_seen": timestamp(row[3], optional=False),
            "last_seen": timestamp(row[4], optional=False),
            "rev": row[5] if len(row) >= 6 else None,
            "highest_pub": timestamp(row[6], optional=True) if len(row) >= 7 else None,
        }
    return BoardCheckpoint.from_dict({**data, "postings": expanded})


@dataclass(frozen=True)
class IncrementalDelta:
    """Result of comparing one board fetch against the Neon-free checkpoint."""

    provider: str
    board_id: str
    http_status: int
    complete: bool
    not_modified: bool
    bytes_transferred: int
    new_ids: tuple[str, ...]
    republished_ids: tuple[str, ...]
    edited_not_repost_ids: tuple[str, ...]
    unchanged_ids: tuple[str, ...]
    closed_ids: tuple[str, ...]
    detail_ids_to_fetch: tuple[str, ...]
    storage_writes_needed: int
    exception_note: str | None = None

    @property
    def has_storage_changes(self) -> bool:
        return bool(self.new_ids or self.republished_ids or self.edited_not_repost_ids or self.closed_ids)


class IncrementalCheckpointStore:
    """Compact, checksummed, Neon-free checkpoint store (atomic file or artifact bytes)."""

    def __init__(self, *, max_bytes: int = DEFAULT_MAX_CHECKPOINT_BYTES) -> None:
        self.max_bytes = max_bytes
        self.boards: dict[str, BoardCheckpoint] = {}

    def get(self, provider: str, board_id: str) -> BoardCheckpoint | None:
        return self.boards.get(_board_key(provider, board_id))

    def put(self, checkpoint: BoardCheckpoint) -> None:
        self.boards[_board_key(checkpoint.provider, checkpoint.board_id)] = checkpoint

    def export_bytes(self) -> bytes:
        payload = {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "boards": {key: _compact_checkpoint_board(board) for key, board in sorted(self.boards.items())},
        }
        body = _canonical_json(payload)
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        envelope = _canonical_json({"sha256": sha, "payload": payload}).encode("utf-8")
        if len(envelope) > self.max_bytes:
            raise ValueError(f"checkpoint exceeds bounded cap ({len(envelope)} > {self.max_bytes} bytes)")
        return envelope

    @classmethod
    def from_bytes(cls, raw: bytes, *, max_bytes: int = DEFAULT_MAX_CHECKPOINT_BYTES) -> IncrementalCheckpointStore:
        if len(raw) > max_bytes:
            raise ValueError("checkpoint snapshot exceeds max_bytes")
        outer = json.loads(raw.decode("utf-8"))
        if not isinstance(outer, dict) or "sha256" not in outer or "payload" not in outer:
            raise ValueError("checkpoint envelope is malformed")
        payload = outer["payload"]
        expected_sha = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
        if outer["sha256"] != expected_sha:
            raise ValueError("checkpoint checksum mismatch")
        version = payload.get("schema_version")
        if type(version) is not int or version not in (1, CHECKPOINT_SCHEMA_VERSION):
            raise ValueError("unsupported checkpoint schema version")
        store = cls(max_bytes=max_bytes)
        boards = payload.get("boards")
        if not isinstance(boards, dict):
            raise TypeError("checkpoint boards are malformed")
        for key, board_dict in boards.items():
            if not isinstance(board_dict, dict):
                raise TypeError("checkpoint board is malformed")
            store.boards[str(key)] = (
                BoardCheckpoint.from_dict(board_dict) if version == 1
                else _expand_checkpoint_board(board_dict)
            )
        return store

    def save_atomic(self, path: Path) -> int:
        raw = self.export_bytes()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, path)
        return len(raw)

    @classmethod
    def load(cls, path: Path, *, max_bytes: int = DEFAULT_MAX_CHECKPOINT_BYTES) -> IncrementalCheckpointStore:
        if not path.exists():
            return cls(max_bytes=max_bytes)
        return cls.from_bytes(path.read_bytes(), max_bytes=max_bytes)


class IncrementalFunnel:
    """Single shared incremental discovery & change-detection funnel for all 12 ATS adapters."""

    def __init__(
        self,
        checkpoint_store: IncrementalCheckpointStore,
        *,
        contracts: Mapping[str, ATSAdapterContract] = ADAPTER_CONTRACTS,
    ) -> None:
        self.checkpoints = checkpoint_store
        self.contracts = contracts

    def contract_for(self, provider: str) -> ATSAdapterContract:
        key = provider.strip().casefold()
        validate_adapter_contracts((key,), contracts=self.contracts)
        return self.contracts[key]

    def plan_board_request(self, provider: str, board_id: str) -> dict[str, Any]:
        """Return conditional HTTP headers and smallest supported fetch mode for one board."""
        contract = self.contract_for(provider)
        prev = self.checkpoints.get(contract.provider, board_id)
        headers: dict[str, str] = {}
        if contract.supports_conditional_http and prev is not None:
            if prev.etag:
                headers["If-None-Match"] = prev.etag
            if prev.last_modified:
                headers["If-Modified-Since"] = prev.last_modified
        return {
            "provider": contract.provider,
            "board_id": board_id,
            "fetch_mode": contract.fetch_mode,
            "endpoint_template": contract.smallest_endpoint_template,
            "activation_tier": contract.activation_tier,
            "storage_policy": contract.storage_policy,
            "headers": headers,
            "has_checkpoint": prev is not None,
            "exception_note": contract.exception_note,
        }

    def apply_board_observation(
        self,
        provider: str,
        board_id: str,
        *,
        snapshots: Sequence[PostingSnapshot],
        complete: bool,
        http_status: int = 200,
        response_headers: Mapping[str, str] | None = None,
        observed_at: datetime,
        bytes_transferred: int = 0,
        persist_partial: bool = False,
        full_payload: bool = False,
    ) -> IncrementalDelta:
        """Diff one board observation locally outside Neon and update the compact checkpoint."""
        contract = self.contract_for(provider)
        now_iso = observed_at.astimezone(UTC).isoformat()
        prev = self.checkpoints.get(contract.provider, board_id)
        hdrs = {k.casefold(): v for k, v in (response_headers or {}).items()}

        if http_status == 304:
            if prev is not None:
                self.checkpoints.put(
                    BoardCheckpoint(
                        provider=prev.provider,
                        board_id=prev.board_id,
                        etag=hdrs.get("etag", prev.etag),
                        last_modified=hdrs.get("last-modified", prev.last_modified),
                        index_sha256=prev.index_sha256,
                        last_checked_at=now_iso,
                        last_complete_at=prev.last_complete_at,
                        planning_seeded_at=prev.planning_seeded_at,
                        last_full_payload_at=prev.last_full_payload_at,
                        last_lightweight_pub_miss_at=prev.last_lightweight_pub_miss_at,
                        last_lightweight_detail_shape_miss_at=prev.last_lightweight_detail_shape_miss_at,
                        postings=dict(prev.postings),
                    )
                )
            unchanged = tuple(sorted(pid for pid, rec in (prev.postings if prev else {}).items() if rec.status == "active"))
            return IncrementalDelta(
                provider=contract.provider,
                board_id=board_id,
                http_status=304,
                complete=True,
                not_modified=True,
                bytes_transferred=bytes_transferred,
                new_ids=(),
                republished_ids=(),
                edited_not_repost_ids=(),
                unchanged_ids=unchanged,
                closed_ids=(),
                detail_ids_to_fetch=(),
                storage_writes_needed=0,
                exception_note=contract.exception_note,
            )

        if http_status != 200:
            # Never emit false closures or corrupt checkpoint on failed/rate-limited reads.
            return IncrementalDelta(
                provider=contract.provider,
                board_id=board_id,
                http_status=http_status,
                complete=False,
                not_modified=False,
                bytes_transferred=bytes_transferred,
                new_ids=(),
                republished_ids=(),
                edited_not_repost_ids=(),
                unchanged_ids=(),
                closed_ids=(),
                detail_ids_to_fetch=(),
                storage_writes_needed=0,
                exception_note=contract.exception_note,
            )

        prev_postings = prev.postings if prev is not None else {}
        new_ids: list[str] = []
        republished_ids: list[str] = []
        edited_not_repost_ids: list[str] = []
        unchanged_ids: list[str] = []
        next_postings: dict[str, PostingCheckpointRecord] = {}
        seen_now: set[str] = set()

        for snap in sorted(snapshots, key=lambda s: s.posting_id):
            pid = snap.posting_id
            if pid in seen_now:
                continue
            seen_now.add(pid)
            old = prev_postings.get(pid)
            if old is None or old.status == "closed":
                new_ids.append(pid)
                next_postings[pid] = PostingCheckpointRecord(
                    pub=snap.publication_token,
                    sig=snap.content_sha256,
                    status="active",
                    first_seen=old.first_seen if old is not None else now_iso,
                    last_seen=now_iso,
                    rev=snap.provider_revision,
                )
                continue

            historical_pub = old.highest_pub or old.pub
            old_pub = _parse_iso(historical_pub)
            new_pub = _parse_iso(snap.publication_token)
            if old_pub is not None and new_pub is not None and new_pub > old_pub:
                # Genuine repost: employer publication timestamp strictly advanced.
                republished_ids.append(pid)
                next_postings[pid] = PostingCheckpointRecord(
                    pub=snap.publication_token,
                    sig=snap.content_sha256,
                    status="active",
                    first_seen=old.first_seen,
                    last_seen=now_iso,
                    rev=snap.provider_revision,
                )
            elif snap.content_sha256 != old.sig or snap.publication_token != old.pub:
                # Corrections and absent publication evidence are not reposts.
                # Keep the latest observed date for membership/freshness and
                # the previous maximum separately for future repost detection.
                # Reappearance of that same maximum is not a newer release.
                edited_not_repost_ids.append(pid)
                next_postings[pid] = PostingCheckpointRecord(
                    pub=snap.publication_token,
                    sig=snap.content_sha256,
                    status="active",
                    first_seen=old.first_seen,
                    last_seen=now_iso,
                    rev=snap.provider_revision,
                    highest_pub=historical_pub if old_pub is not None and (
                        new_pub is None or new_pub < old_pub
                    ) else None,
                )
            else:
                unchanged_ids.append(pid)
                next_postings[pid] = PostingCheckpointRecord(
                    pub=old.pub,
                    sig=old.sig,
                    status="active",
                    first_seen=old.first_seen,
                    last_seen=now_iso,
                    rev=snap.provider_revision,
                    highest_pub=old.highest_pub,
                )

        closed_ids: list[str] = []
        if complete:
            for pid, old in sorted(prev_postings.items()):
                if pid not in seen_now and old.status == "active":
                    closed_ids.append(pid)
                    next_postings[pid] = PostingCheckpointRecord(
                        pub=old.pub,
                        sig=old.sig,
                        status="closed",
                        first_seen=old.first_seen,
                        last_seen=now_iso,
                        highest_pub=old.highest_pub,
                    )
                elif pid not in seen_now:
                    next_postings[pid] = old
        else:
            # Partial fetch: keep unseen previously-active postings untouched (zero false closures).
            for pid, old in prev_postings.items():
                if pid not in seen_now:
                    next_postings[pid] = old

        index_sig = hashlib.sha256(
            _canonical_json(sorted((s.posting_id, s.publication_token, s.content_sha256) for s in snapshots)).encode("utf-8")
        ).hexdigest()

        if complete or persist_partial:
            self.checkpoints.put(
                BoardCheckpoint(
                    provider=contract.provider,
                    board_id=board_id,
                    etag=(hdrs.get("etag", prev.etag if prev else None) if complete else None),
                    last_modified=(hdrs.get("last-modified", prev.last_modified if prev else None) if complete else None),
                    index_sha256=index_sig if complete else None,
                    last_checked_at=now_iso,
                    last_complete_at=now_iso if complete else (prev.last_complete_at if prev else None),
                    planning_seeded_at=prev.planning_seeded_at if prev else None,
                    last_full_payload_at=now_iso if full_payload else (prev.last_full_payload_at if prev else None),
                    last_lightweight_pub_miss_at=prev.last_lightweight_pub_miss_at if prev else None,
                    last_lightweight_detail_shape_miss_at=prev.last_lightweight_detail_shape_miss_at if prev else None,
                    postings=next_postings,
                )
            )

        detail_ids = tuple(sorted(new_ids + republished_ids + edited_not_repost_ids))
        writes_needed = (
            len(new_ids) + len(republished_ids) + len(edited_not_repost_ids) + len(closed_ids)
            if contract.storage_policy == "delta_only"
            else 0
        )
        return IncrementalDelta(
            provider=contract.provider,
            board_id=board_id,
            http_status=http_status,
            complete=complete,
            not_modified=False,
            bytes_transferred=bytes_transferred,
            new_ids=tuple(sorted(new_ids)),
            republished_ids=tuple(sorted(republished_ids)),
            edited_not_repost_ids=tuple(sorted(edited_not_repost_ids)),
            unchanged_ids=tuple(sorted(unchanged_ids)),
            closed_ids=tuple(sorted(closed_ids)),
            detail_ids_to_fetch=detail_ids,
            storage_writes_needed=writes_needed,
            exception_note=contract.exception_note,
        )

    def storage_write_payload(
        self,
        delta: IncrementalDelta,
        normalized_jobs_by_id: Mapping[str, Any],
        *,
        observed_at: datetime,
    ) -> dict[str, Any]:
        """Emit new, republished, and edited payloads; edits do not imply freshness."""
        contract = self.contract_for(delta.provider)
        if contract.storage_policy != "delta_only":
            return {
                "storage_policy": contract.storage_policy,
                "upsert_jobs": [],
                "close_events": [],
                "skipped_unchanged": len(delta.unchanged_ids) + len(delta.edited_not_repost_ids),
            }
        now_iso = observed_at.astimezone(UTC).isoformat()
        upsert_ids = set(delta.new_ids) | set(delta.republished_ids) | set(delta.edited_not_repost_ids)
        upserts = [
            normalized_jobs_by_id[pid]
            for pid in sorted(upsert_ids)
            if pid in normalized_jobs_by_id
        ]
        closures = [
            {
                "source": delta.provider,
                "source_board_id": delta.board_id,
                "source_job_id": pid,
                "status": "closed",
                "observed_at": now_iso,
            }
            for pid in delta.closed_ids
        ]
        return {
            "storage_policy": contract.storage_policy,
            "upsert_jobs": upserts,
            "close_events": closures,
            "skipped_unchanged": len(delta.unchanged_ids),
        }
