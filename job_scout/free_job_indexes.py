"""Fixture-only research adapters for keyless free indexes; live authority not integrated.

Scope (JOB-5 / P1 free job indexes):
- ``yubhub``: CC BY 4.0 (commercial permitted with attribution "Data by YubHub" + https://yubhub.co).
  Typed REST ``/search`` and ``/stats/by-facet/{type}/{value}`` only. Public facet feeds have no proved JobSummary contract. 30 req/min/IP; 10-minute cooldown on HTTP 429.
- ``jobseveryhour``: Free for personal and commercial projects with attribution link back to the
  job page or https://jobseveryhour.com, and at most one fetch per feed per hour. Feed items link
  to intermediary ``jobseveryhour.com/job/{id}/`` pages, so leads remain held as
  ``needs_employer_url_resolution`` until the actual resolver response contract and authorization are established.
- ``pegel``: CC0 1.0 structured facts (excludes employer descriptions/logos; credit "Source: Pegel"
  + ``pegelUrl``). Keyless ``/api/v1/jobs`` across configured European city markets (gracefully
  skipping HTTP 404 for unpublished markets). 60 req/min/IP; honors ``Retry-After`` on HTTP 429.

All adapters are fixture-only and default-off, persist mock cooldowns/hourly feed fences/ETags in the existing
``SourceDiscoveryStore`` cursor table (no new database or table), isolate failures per source,
ignore index timestamps as proof of employer publication age, and exercise only exact supported ATS
coordinates through ``job_scout.exact_core_posting.observe_exact_core_posting`` and ``match_job``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from job_scout.domain.models import Job, JobMatch, MatchDecision
from job_scout.europe_brief_policy import approved_europe_brief
from job_scout.exact_core_posting import (
    CORE_DETAIL_PROVIDERS,
    MAX_AGE_HOURS,
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.headcountlabs import extract_posting_coordinates
from job_scout.matching.matcher import match_job
from job_scout.search_brief import SearchBrief
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.shared_index_quota import MAX_RUN_RECORDS, MAX_RUN_REQUESTS
from job_scout.storage.source_discovery import SourceDiscoveryStore, _begin_write
from job_scout.storage.sqlite import SQLiteRepository

DEFAULT_USER_AGENT = "JobSift-FreeIndexDiscovery/1.0 (+https://github.com/NicoCipher/JobSift)"
CURSOR_SOURCE_PREFIX = "free-index:"
MAX_COOLDOWN_SECONDS = 86_400
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 2_000_000
JEH_MIN_FEED_INTERVAL_SECONDS = 3_600
YUBHUB_DEFAULT_COOLDOWN_SECONDS = 600
PEGEL_DEFAULT_COOLDOWN_SECONDS = 60
JEH_DEFAULT_COOLDOWN_SECONDS = 3_600

YUBHUB_API_BASE = "https://api.yubhub.co"
YUBHUB_FEEDS_BASE = "https://feeds.yubhub.co"
JEH_BASE = "https://jobseveryhour.com"
PEGEL_BASE = "https://pegel.berlin"

DEFAULT_PEGEL_MARKETS = ("berlin", "hamburg", "munich", "paris")
DEFAULT_JEH_FEEDS = (
    ("us", f"{JEH_BASE}/api/v1/remote.json"),
    ("us", f"{JEH_BASE}/api/v1/categories/engineering.json"),
    ("europe", f"{JEH_BASE}/api/v1/locations/europe.json"),
)
DEFAULT_YUBHUB_FACETS: tuple[tuple[str, str, str], ...] = ()
DEFAULT_YUBHUB_SEARCHES = (
    ("us", {"q": "software engineer", "country": "US", "arrangement": "remote"}),
    ("europe", {"q": "software engineer", "arrangement": "remote"}),
)

_EU_COUNTRY_NAMES = frozenset(
    {
        "austria", "belgium", "bulgaria", "croatia", "cyprus", "czechia", "czech republic",
        "denmark", "estonia", "finland", "france", "germany", "greece", "hungary", "ireland",
        "italy", "latvia", "lithuania", "luxembourg", "malta", "netherlands", "poland",
        "portugal", "romania", "slovakia", "slovenia", "spain", "sweden", "switzerland",
        "norway", "iceland", "united kingdom", "uk", "europe", "eu", "emea",
    }
)
_EU_COUNTRY_CODES = frozenset(
    {
        "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
        "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "CH",
        "NO", "IS", "GB", "UK",
    }
)
_INTERMEDIARY_HOSTS = frozenset({"jobseveryhour.com", "www.jobseveryhour.com", "yubhub.co", "www.yubhub.co", "pegel.berlin", "www.pegel.berlin"})
_NON_SOFTWARE_EXCLUDED_PROVIDERS = frozenset({"rippling", "bamboohr"})


@dataclass(frozen=True)
class FreeIndexSpec:
    """Terms, license, attribution, and polling policy for one free job index."""

    source: str
    display_name: str
    license_id: str
    commercial_permitted: bool
    terms_status: str
    attribution_text: str
    attribution_url: str
    rate_limit_rpm: int
    default_cooldown_seconds: int
    min_feed_interval_seconds: int = 0
    requires_employer_url_resolution: bool = False
    stores_descriptions: bool = False
    default_enabled: bool = False
    env_flag: str = ""
    terms_url: str = ""


FREE_INDEX_SPECS: Mapping[str, FreeIndexSpec] = {
    "yubhub": FreeIndexSpec(
        source="yubhub",
        display_name="YubHub",
        license_id="CC-BY-4.0",
        commercial_permitted=True,
        terms_status="cleared_cc_by_4_0",
        attribution_text="Data by YubHub",
        attribution_url="https://yubhub.co",
        rate_limit_rpm=30,
        default_cooldown_seconds=YUBHUB_DEFAULT_COOLDOWN_SECONDS,
        min_feed_interval_seconds=3_600,
        requires_employer_url_resolution=False,
        stores_descriptions=False,
        default_enabled=False,
        env_flag="JOBSIFT_FREE_INDEX_YUBHUB_ENABLED",
        terms_url="https://yubhub.co/terms",
    ),
    "jobseveryhour": FreeIndexSpec(
        source="jobseveryhour",
        display_name="Jobs Every Hour",
        license_id="JEH-Public-API-Commercial-Attribution",
        commercial_permitted=True,
        terms_status="cleared_commercial_with_linkback",
        attribution_text="Source: Jobs Every Hour",
        attribution_url="https://jobseveryhour.com",
        rate_limit_rpm=60,
        default_cooldown_seconds=JEH_DEFAULT_COOLDOWN_SECONDS,
        min_feed_interval_seconds=JEH_MIN_FEED_INTERVAL_SECONDS,
        requires_employer_url_resolution=True,
        stores_descriptions=False,
        default_enabled=False,
        env_flag="JOBSIFT_FREE_INDEX_JEH_ENABLED",
        terms_url="https://jobseveryhour.com/terms/",
    ),
    "pegel": FreeIndexSpec(
        source="pegel",
        display_name="Pegel Jobs",
        license_id="CC0-1.0",
        commercial_permitted=True,
        terms_status="cleared_cc0_facts_only",
        attribution_text="Source: Pegel",
        attribution_url="https://pegel.berlin",
        rate_limit_rpm=60,
        default_cooldown_seconds=PEGEL_DEFAULT_COOLDOWN_SECONDS,
        min_feed_interval_seconds=300,
        requires_employer_url_resolution=False,
        stores_descriptions=False,
        default_enabled=False,
        env_flag="JOBSIFT_FREE_INDEX_PEGEL_ENABLED",
        terms_url="https://pegel.berlin/terms",
    ),
}


@dataclass(frozen=True)
class FreeIndexLead:
    """Normalized lead from a free job index before official employer verification.

    Index dates and flags are strictly non-authoritative provenance kept inside
    ``discovery_evidence`` and never replace the employer's ATS publication date.
    """

    origin_source: str
    record_id: str
    region: str
    employer: str
    title: str
    location: str | None
    remote_hint: bool | None
    official_url: str | None
    intermediary_url: str | None
    ats_candidate: dict[str, Any] | None
    provider_posting_id: str | None
    external_path: str | None
    attribution_text: str
    attribution_url: str
    status: str  # ready_for_verification | needs_employer_url_resolution | unmapped_url | excluded_provider | non_remote | wrong_region | expired
    discovery_evidence: dict[str, Any] = field(default_factory=dict)

    def canonical_dedupe_key(self) -> str:
        """Stable cross-source dedupe key using canonical ATS identity when available."""
        if self.ats_candidate is not None and self.provider_posting_id:
            source = str(self.ats_candidate.get("source") or "")
            target = str(self.ats_candidate.get("target_identity") or "")
            key_tail = self.external_path if (source == "workday" and self.external_path) else self.provider_posting_id
            return f"{self.region}:ats:{target}:{key_tail}"
        if self.official_url:
            parts = urlsplit(self.official_url)
            normalized = f"{parts.scheme.casefold()}://{parts.netloc.casefold()}{parts.path.rstrip('/')}"
            return f"{self.region}:url:{hashlib.sha256(normalized.encode()).hexdigest()[:24]}"
        return f"{self.region}:origin:{self.origin_source}:{self.record_id}"


@dataclass(frozen=True)
class SourceFetchOutcome:
    """Per-source fetch result isolated so one broken source never blocks others."""

    source: str
    enabled: bool
    requests_made: int = 0
    bytes_transferred: int = 0
    not_modified_hits: int = 0
    raw_rows: int = 0
    leads: tuple[FreeIndexLead, ...] = ()
    skipped_reason: str | None = None
    error: str | None = None
    cooldown_applied: bool = False
    status_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class VerificationOutcome:
    """Result of verifying one deduplicated lead against the official employer ATS."""

    origin_source: str
    record_id: str
    region: str
    ats_source: str | None
    verification_status: str
    freshness_status: str | None
    match_decision: str | None
    match_reasons: tuple[str, ...]
    employer_requests: int
    bytes_transferred: int
    attribution_text: str
    attribution_url: str
    job: Job | None = None
    match: JobMatch | None = None
    discovery_evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class FreeIndexRunReport:
    """Aggregate report for a free job-index discovery + verification run."""

    source_outcomes: tuple[SourceFetchOutcome, ...]
    total_raw_rows: int
    total_leads: int
    unique_leads: int
    duplicates_suppressed: int
    prior_seen_suppressed: int
    index_requests: int
    index_bytes: int
    employer_requests: int
    employer_bytes: int
    fixture_strong_match: int
    verification_outcomes: tuple[VerificationOutcome, ...]
    rejection_counts: dict[str, int]
    by_source: dict[str, dict[str, Any]]
    by_region: dict[str, dict[str, int]]
    attributions: tuple[dict[str, str], ...]

    @property
    def total_requests(self) -> int:
        return self.index_requests + self.employer_requests

    @property
    def fixture_strong_match_yield_per_request(self) -> float:
        total = self.total_requests
        return round(self.fixture_strong_match / total, 4) if total > 0 else 0.0

    @property
    def fixture_strong_match_yield_per_index_request(self) -> float:
        return round(self.fixture_strong_match / self.index_requests, 4) if self.index_requests > 0 else 0.0

    def public_summary(self) -> dict[str, Any]:
        """Aggregate fixture summary; no raw URLs, IDs or private employer coordinates."""
        return {
            "mode": "fixture_only",
            "delivery_authorized": False,
            "total_raw_rows": self.total_raw_rows,
            "total_leads": self.total_leads,
            "unique_leads": self.unique_leads,
            "duplicates_suppressed": self.duplicates_suppressed,
            "prior_seen_suppressed": self.prior_seen_suppressed,
            "index_requests": self.index_requests,
            "index_bytes": self.index_bytes,
            "employer_requests": self.employer_requests,
            "employer_bytes": self.employer_bytes,
            "total_requests": self.total_requests,
            "fixture_strong_match": self.fixture_strong_match,
            "fixture_strong_match_yield_per_request": self.fixture_strong_match_yield_per_request,
            "fixture_strong_match_yield_per_index_request": self.fixture_strong_match_yield_per_index_request,
            "dedupe_rate": round(self.duplicates_suppressed / self.total_leads, 4) if self.total_leads else 0.0,
            "bytes_per_request": round((self.index_bytes + self.employer_bytes) / self.total_requests, 1)
            if self.total_requests
            else 0.0,
            "rejection_counts": dict(sorted(self.rejection_counts.items())),
            "by_source": self.by_source,
            "by_region": self.by_region,
            "attributions": list(self.attributions),
        }


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().casefold() == "true"


def is_index_enabled(source: str, *, explicit: bool | None = None) -> bool:
    """Fixture selection only; not live authorization. Explicit flags must be literal booleans."""
    spec = FREE_INDEX_SPECS.get(source)
    if spec is None or not spec.commercial_permitted:
        return False
    if explicit is not None:
        return explicit is True
    return _env_truthy("JOBSIFT_FREE_INDEXES_ENABLED") and _env_truthy(spec.env_flag)


def _fixture_headers(headers: httpx.Headers) -> bool:
    # Only ordinary HTTPX default headers; no arbitrary key, cookie or auth values.
    if len(headers.raw) != 4 or set(headers) != {"accept", "accept-encoding", "connection", "user-agent"}:
        return False
    return (
        headers["accept"] == "*/*"
        and headers["connection"] == "keep-alive"
        and headers["user-agent"] == f"python-httpx/{httpx.__version__}"
        and set(headers["accept-encoding"].split(", ")) <= {"gzip", "deflate", "br", "zstd"}
    )


def _fixture_client(client: httpx.Client) -> bool:
    """No live transport is authorized until shared runtime authority is wired."""
    return (
        type(client) is httpx.Client
        and type(client._transport) is httpx.MockTransport
        and client.trust_env is False
        and client.auth is None
        and not client.cookies
        and not client.params
        and _fixture_headers(client.headers)
        and not client._mounts
        and not any(client.event_hooks.values())
    )


def _fixture_store(store: SourceDiscoveryStore | None) -> bool:
    return (
        type(store) is SourceDiscoveryStore
        and type(store.repository) is SQLiteRepository
        and not store.repository.remote_url
    )


def _cursor_source(source: str) -> str:
    return f"{CURSOR_SOURCE_PREFIX}{source}"


def _read_json_cursor(store: SourceDiscoveryStore | None, source: str, query_id: str) -> dict[str, Any] | None:
    if store is None:
        return None
    row = store.get_cursor(discovery_source=_cursor_source(source), query_id=query_id)
    if not row:
        return None
    raw = row.get("crawl_id")
    if not isinstance(raw, str) or not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_json_cursor(
    store: SourceDiscoveryStore | None,
    source: str,
    query_id: str,
    payload: dict[str, Any],
    *,
    now: datetime,
) -> None:
    if store is None:
        return
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    store.set_cursor(
        discovery_source=_cursor_source(source),
        query_id=query_id,
        crawl_id=encoded,
        page=0,
        pages=1,
        updated_at=now.astimezone(UTC),
    )


def _parse_retry_after(raw: str | None, now: datetime, default_seconds: int) -> int:
    if raw is None or not raw.strip():
        return default_seconds
    text = raw.strip()
    if text.isdigit():
        return min(max(int(text), 1), MAX_COOLDOWN_SECONDS)
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return default_seconds
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = int((dt.astimezone(UTC) - now.astimezone(UTC)).total_seconds())
    return min(max(delta, 1), MAX_COOLDOWN_SECONDS)


def _cooldown_active(store: SourceDiscoveryStore | None, source: str, now: datetime) -> bool:
    state = _read_json_cursor(store, source, "__cooldown__")
    if not state:
        return False
    until_raw = state.get("until")
    if not isinstance(until_raw, str):
        return False
    try:
        until = datetime.fromisoformat(until_raw)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return now.astimezone(UTC) < until.astimezone(UTC)


def _set_cooldown(
    store: SourceDiscoveryStore | None,
    source: str,
    *,
    now: datetime,
    seconds: int,
    reason: str,
) -> None:
    until = now.astimezone(UTC) + timedelta(seconds=min(max(seconds, 1), MAX_COOLDOWN_SECONDS))
    _write_json_cursor(
        store,
        source,
        "__cooldown__",
        {"until": until.isoformat(), "reason": reason, "seconds": seconds},
        now=now,
    )


def _feed_cache_key(url: str) -> str:
    return "feed:" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]


def _feed_throttled(
    store: SourceDiscoveryStore | None,
    source: str,
    url: str,
    *,
    now: datetime,
    min_interval_seconds: int,
) -> bool:
    if store is None or min_interval_seconds <= 0:
        return False
    state = _read_json_cursor(store, source, _feed_cache_key(url))
    if not state:
        return False
    fetched_raw = state.get("last_fetched_at")
    if not isinstance(fetched_raw, str):
        return False
    try:
        last_fetched = datetime.fromisoformat(fetched_raw)
    except ValueError:
        return False
    if last_fetched.tzinfo is None:
        last_fetched = last_fetched.replace(tzinfo=UTC)
    return (now.astimezone(UTC) - last_fetched.astimezone(UTC)).total_seconds() < min_interval_seconds


def _is_intermediary_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return True
    return host in _INTERMEDIARY_HOSTS


def _safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 2048:
        return None
    try:
        parsed = urlsplit(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            return None
        # Accessing .port can itself raise for malformed authority.
        _ = parsed.port
    except ValueError:
        return None
    return cleaned


def _epoch_ms_to_iso(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _looks_europe_location(location: str | None) -> bool:
    if not location:
        return False
    lowered = location.casefold()
    if any(token in lowered for token in ("worldwide", "anywhere", "global")):
        return True
    words = set(re.findall(r"[a-z]+", lowered))
    if words & _EU_COUNTRY_NAMES:
        return True
    for name in _EU_COUNTRY_NAMES:
        if " " in name and name in lowered:
            return True
    codes = set(re.findall(r"\b[A-Z]{2}\b", location))
    return bool(codes & _EU_COUNTRY_CODES)


def _classify_official_url(
    raw_url: Any,
    *,
    fallback_posting_id: str | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> tuple[str | None, dict[str, Any] | None, str | None, str | None, str]:
    """Resolve an employer URL to canonical ATS coordinates without guessing."""
    url = _safe_http_url(raw_url)
    if url is None:
        return None, None, None, None, "unmapped_url"
    if _is_intermediary_url(url):
        return None, None, None, None, "needs_employer_url_resolution"
    if candidate_extractor is not candidate_from_url:
        raise ValueError("fixture extractor must be the canonical pure parser")
    candidate = candidate_from_url(url)
    if candidate is None:
        return url, None, None, None, "unmapped_url"
    source = str(candidate.get("source") or "")
    if source in _NON_SOFTWARE_EXCLUDED_PROVIDERS:
        return url, candidate, None, None, "excluded_provider"
    posting_id, external_path = extract_posting_coordinates(
        url, candidate, source_posting_id=fallback_posting_id
    )
    if not posting_id:
        return url, candidate, None, external_path, "deferred_missing_posting_id"
    return url, candidate, posting_id, external_path, "ready_for_verification"


def _software_title_hint(title: str) -> bool:
    """Broad prefilter only — final eligibility always runs through JobSift's matcher."""
    lowered = title.casefold()
    if not lowered.strip():
        return False
    return any(
        term in lowered
        for term in (
            "engineer",
            "developer",
            "programmer",
            "architect",
            "backend",
            "back-end",
            "frontend",
            "front-end",
            "full-stack",
            "fullstack",
            "mobile",
            "ios",
            "android",
            "software",
            "sre",
            "devops",
            "platform",
            "python",
            "typescript",
            "golang",
            "rust",
            "java",
            "react",
        )
    )


def _reserve_fixture_jeh_attempt(store, key, *, now):
    """Reserve one mock feed attempt before send; never release on failed reply.

    This SQLite-only test gate is not shared production authorization.
    """
    if not _fixture_store(store) or now.utcoffset() is None:
        return "feed_reservation_unavailable", None
    current = now.astimezone(UTC)
    try:
        with store.repository.connect() as connection:
            _begin_write(connection)
            row = connection.execute(
                "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                (_cursor_source("jobseveryhour"), key),
            ).fetchone()
            etag = None
            if row is not None:
                state = json.loads(row["crawl_id"])
                last = datetime.fromisoformat(state["last_fetched_at"])
                if last.utcoffset() is None:
                    raise ValueError("invalid fixture cursor clock")
                if current - last < timedelta(seconds=JEH_MIN_FEED_INTERVAL_SECONDS):
                    return "feed_interval_active", None
                etag = state.get("etag")
                if etag is not None and not isinstance(etag, str):
                    raise ValueError("invalid fixture cursor ETag")
            connection.execute(
                "INSERT INTO source_discovery_cursors "
                "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
                "crawl_id=excluded.crawl_id,updated_at=excluded.updated_at",
                (_cursor_source("jobseveryhour"), key,
                 json.dumps({"last_fetched_at":current.isoformat(),"etag":etag}),
                 0, 1, current.isoformat()),
            )
        return None, etag
    except Exception:  # noqa: BLE001 - deny every uncertain fixture reservation before send
        return "feed_reservation_unavailable", None


def _complete_fixture_jeh_attempt(store, key, *, now, etag):
    """Only the original reserved attempt may change its cached ETag."""
    with store.repository.connect() as connection:
        _begin_write(connection)
        instant = now.astimezone(UTC).isoformat()
        row = connection.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            (_cursor_source("jobseveryhour"), key),
        ).fetchone()
        if row is None:
            return
        state = json.loads(row["crawl_id"])
        if state.get("last_fetched_at") != instant:
            return
        connection.execute(
            "UPDATE source_discovery_cursors SET crawl_id=? WHERE discovery_source=? AND query_id=?",
            (json.dumps({"last_fetched_at":instant,"etag":etag}), _cursor_source("jobseveryhour"), key),
        )


def _http_get_json(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    store: SourceDiscoveryStore | None = None,
    source: str,
    now: datetime,
    default_cooldown_seconds: int,
    min_feed_interval_seconds: int = 0,
    honor_feed_interval: bool = False,
    pegel_fixture_session=None,
    yubhub_fixture_session=None,
    fixture_region: str | None = None,
) -> tuple[Any | None, int, int, bool, bool, str | None]:
    """Perform one guarded GET with cursor-backed ETag, hourly fence, and 429 cooldown."""
    if not _fixture_client(client):
        return None, 0, 0, False, False, "shared_authority_unavailable"
    spec = FREE_INDEX_SPECS[source]
    cache_key = _feed_cache_key(str(httpx.URL(url, params=params)))
    if source != "jobseveryhour" and honor_feed_interval and _feed_throttled(
        store, source, str(httpx.URL(url, params=params)), now=now, min_interval_seconds=min_feed_interval_seconds
    ):
        return None, 0, 0, False, False, "feed_interval_active"

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json",
    }
    if source == "jobseveryhour":
        denied, etag = _reserve_fixture_jeh_attempt(store, cache_key, now=now)
        if denied:
            return None, 0, 0, False, False, denied
    else:
        cached = _read_json_cursor(store, source, cache_key)
        etag = cached.get("etag") if cached else None
    if isinstance(etag, str) and etag.strip():
        headers["If-None-Match"] = etag.strip()

    permit = None
    session = pegel_fixture_session if pegel_fixture_session is not None else yubhub_fixture_session
    if pegel_fixture_session is not None and yubhub_fixture_session is not None:
        return None, 0, 0, False, False, "shared_authority_unavailable"
    if pegel_fixture_session is not None:
        from job_scout.pegel_fixture_session import PegelFixtureSession

        if source != "pegel" or type(pegel_fixture_session) is not PegelFixtureSession:
            return None, 0, 0, False, False, "shared_authority_unavailable"
        permit = pegel_fixture_session.reserve(client, store, url, params)
        if permit is None:
            return None, 0, 0, False, False, "shared_authority_unavailable"
    elif yubhub_fixture_session is not None:
        from job_scout.yubhub_fixture_session import YubHubFixtureSession

        if source != "yubhub" or type(yubhub_fixture_session) is not YubHubFixtureSession:
            return None, 0, 0, False, False, "shared_authority_unavailable"
        permit = yubhub_fixture_session.reserve(client, store, url, params, region=fixture_region)
        if permit is None:
            return None, 0, 0, False, False, "shared_authority_unavailable"
    try:
        try:
            response = client.get(
                url,
                params=params,
                headers=headers,
                follow_redirects=False,
                timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.RequestError as exc:
            return None, 1, 0, False, False, f"network_error:{type(exc).__name__}"

        body_bytes = len(response.content)
        if permit is not None and not session.settle(permit, response):
            if session.last_rate_limited:
                return None, 1, body_bytes, False, True, "rate_limited_429"
            return None, 1, body_bytes, False, False, "shared_response_held"
    finally:
        # A reserved request has exactly one observation, including a lost
        # or exceptional response. Consume only this still-pending receipt;
        # a successful settlement has already consumed it.
        if permit is not None:
            session.hold_unknown(permit)
    if response.status_code == 304:
        if source == "jobseveryhour":
            _complete_fixture_jeh_attempt(store, cache_key, now=now, etag=etag)
        else:
            _write_json_cursor(store, source, cache_key,
                               {"etag": etag, "last_fetched_at": now.astimezone(UTC).isoformat()}, now=now)
        return None, 1, body_bytes, True, False, "not_modified"
    if response.status_code == 429:
        cooldown = _parse_retry_after(response.headers.get("Retry-After"), now, default_cooldown_seconds)
        _set_cooldown(store, source, now=now, seconds=cooldown, reason="http_429")
        return None, 1, body_bytes, False, True, "rate_limited_429"
    if response.status_code == 404:
        return None, 1, body_bytes, False, False, "not_found_404"
    if response.status_code != 200:
        return None, 1, body_bytes, False, False, f"http_{response.status_code}"
    if body_bytes > MAX_RESPONSE_BYTES:
        return None, 1, body_bytes, False, False, "response_too_large"
    try:
        payload = response.json()
    except ValueError:
        return None, 1, body_bytes, False, False, "malformed_json"

    new_etag = response.headers.get("ETag") or etag
    if source == "jobseveryhour":
        _complete_fixture_jeh_attempt(store, cache_key, now=now, etag=new_etag)
    else:
        _write_json_cursor(
            store, source, cache_key,
            {"etag": new_etag if isinstance(new_etag, str) else None,
             "last_fetched_at": now.astimezone(UTC).isoformat(),
             "attribution": spec.attribution_text}, now=now,
        )
    return payload, 1, body_bytes, False, False, None


def normalize_yubhub_row(
    row: Mapping[str, Any],
    *,
    region: str,
    feed_url: str,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> FreeIndexLead:
    """Normalize only the proved partial typed REST JobSummary contract, not public feed JSON."""
    if candidate_extractor is not candidate_from_url:
        raise ValueError("fixture extractor must be the canonical pure parser")
    spec = FREE_INDEX_SPECS["yubhub"]
    raw_id = row["id"].strip() if type(row.get("id")) is str else ""
    title = str(row.get("title") or "").strip()
    company = str(row.get("company") or "").strip()
    location = str(row.get("location")).strip() if row.get("location") else None
    arrangement = row.get("work_arrangement")
    remote_hint: bool | None = True if arrangement == "remote" else (False if arrangement in ("onsite", "on-site", "hybrid") else None)

    raw_url = row.get("source_url") if type(row.get("source_url")) is str else None
    parts = urlsplit(feed_url)
    typed_surface = (
        parts.scheme == "https" and parts.netloc == "api.yubhub.co"
        and (parts.path == "/search" or re.fullmatch(r"/stats/by-facet/[^/]+/[^/]+", parts.path))
    )
    if not typed_surface:
        raw_url = None

    official_url, ats_candidate, posting_id, external_path, status = _classify_official_url(
        raw_url, candidate_extractor=candidate_extractor
    )
    if not typed_surface:
        status = "deferred_unproven_source_surface"
    elif not raw_id:
        status = "deferred_unproven_source_identity"
    elif status == "ready_for_verification" and remote_hint is False:
        status = "non_remote"
    if status == "ready_for_verification" and region == "europe" and location and not _looks_europe_location(location):
        status = "wrong_region"

    enriched_iso = _epoch_ms_to_iso(row.get("enriched_at"))
    index_date = enriched_iso
    return FreeIndexLead(
        origin_source="yubhub",
        record_id=raw_id or "missing",
        region=region,
        employer=company,
        title=title,
        location=location,
        remote_hint=remote_hint,
        official_url=official_url,
        intermediary_url=None,
        ats_candidate=ats_candidate,
        provider_posting_id=posting_id,
        external_path=external_path,
        attribution_text=spec.attribution_text,
        attribution_url=spec.attribution_url,
        status=status,
        discovery_evidence={
            "index_source": "yubhub",
            "license": spec.license_id,
            "attribution": spec.attribution_text,
            "attribution_url": spec.attribution_url,
            "feed_surface": urlsplit(feed_url).path,
            "non_authoritative_index_date": index_date,
            "authoritative_publication_date": False,
        },
    )


def _fixture_resolution_map(value: dict[str, str] | None) -> bool:
    return value is None  # no saved, documented JEH resolver contract


def normalize_jeh_row(
    row: Mapping[str, Any],
    *,
    region: str,
    feed_url: str,
    employer_url_resolver: dict[str, str] | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> FreeIndexLead:
    """Normalize one Jobs Every Hour ``/api/v1/*.json`` item.

    Feed entries link to intermediary ``jobseveryhour.com/job/{id}/`` pages. The resolver contract is unproven, so leads stay held as
    ``needs_employer_url_resolution`` and never enter verified ATS checks or delivery.
    """
    spec = FREE_INDEX_SPECS["jobseveryhour"]
    raw_id = str(row.get("id") or "").strip()
    title = str(row.get("title") or "").strip()
    company = str(row.get("company") or "").strip()
    location = str(row.get("location")).strip() if row.get("location") else None
    remote_raw = row.get("remote")
    remote_hint = remote_raw if isinstance(remote_raw, bool) else None
    intermediary_url = _safe_http_url(row.get("url"))

    if not _fixture_resolution_map(employer_url_resolver):
        raise ValueError("JEH employer resolution contract unavailable")
    if candidate_extractor is not candidate_from_url:
        raise ValueError("fixture extractor must be the canonical pure parser")
    official_url, ats_candidate, posting_id, external_path, status = (
        None, None, None, None, "needs_employer_url_resolution",
    )

    if status in {"ready_for_verification", "needs_employer_url_resolution"} and remote_hint is False:
        status = "non_remote"
    if status == "ready_for_verification" and region == "europe" and location and not _looks_europe_location(location):
        status = "wrong_region"

    attr_url = intermediary_url or spec.attribution_url
    return FreeIndexLead(
        origin_source="jobseveryhour",
        record_id=raw_id or "missing",
        region=region,
        employer=company,
        title=title,
        location=location,
        remote_hint=remote_hint,
        official_url=official_url,
        intermediary_url=intermediary_url,
        ats_candidate=ats_candidate,
        provider_posting_id=posting_id,
        external_path=external_path,
        attribution_text=spec.attribution_text,
        attribution_url=attr_url,
        status=status,
        discovery_evidence={
            "index_source": "jobseveryhour",
            "license": spec.license_id,
            "attribution": spec.attribution_text,
            "attribution_url": attr_url,
            "feed_surface": urlsplit(feed_url).path,
            "non_authoritative_index_date": row.get("posted_at") or row.get("posted"),
            "authoritative_publication_date": False,
        },
    )


def normalize_pegel_row(
    row: Mapping[str, Any],
    *,
    region: str = "europe",
    market: str = "berlin",
    publication_eligibility_version: int | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> FreeIndexLead:
    """Normalize one Pegel ``/api/v1/jobs`` item (CC0 1.0 structured facts only)."""
    spec = FREE_INDEX_SPECS["pegel"]
    raw_id = str(row.get("id") or "").strip()
    title = str(row.get("title") or "").strip()
    company_raw = row.get("company")
    company = str(company_raw.get("name") or "").strip() if isinstance(company_raw, Mapping) else str(company_raw or "").strip()
    location = str(row.get("location")).strip() if row.get("location") else None
    remote_mode = row.get("remoteModeTier")
    remote_hint: bool | None = (
        True if remote_mode == "remote-only" else (False if remote_mode in ("onsite", "hybrid") else None)
    )
    job_status = row.get("status")
    candidate_credit = _safe_http_url(row.get("pegelUrl"))
    credit_parts = urlsplit(candidate_credit) if candidate_credit else None
    valid_credit = bool(credit_parts and credit_parts.scheme == "https"
                        and credit_parts.netloc == "pegel.berlin"
                        and credit_parts.path.startswith("/jobs/")
                        and len(credit_parts.path) > len("/jobs/")
                        and not credit_parts.query and not credit_parts.fragment)
    pegel_url = candidate_credit if valid_credit else spec.attribution_url

    official_url, ats_candidate, posting_id, external_path, status = _classify_official_url(
        row.get("atsUrl"), candidate_extractor=candidate_extractor
    )
    if type(publication_eligibility_version) is not int or publication_eligibility_version != 1:
        status = "deferred_unproven_publication_contract"
    elif not valid_credit:
        status = "deferred_missing_exact_source_attribution"
    elif not raw_id:
        status = "deferred_unproven_source_identity"
    elif job_status == "expired":
        status = "expired"
    elif job_status != "active":
        status = "deferred_unknown_index_status"
    elif status == "ready_for_verification" and remote_hint is not True:
        status = "non_remote" if remote_hint is False else "deferred_remote_hint_unproven"

    return FreeIndexLead(
        origin_source="pegel",
        record_id=raw_id or "missing",
        region=region,
        employer=company,
        title=title,
        location=location,
        remote_hint=remote_hint,
        official_url=official_url,
        intermediary_url=pegel_url,
        ats_candidate=ats_candidate,
        provider_posting_id=posting_id,
        external_path=external_path,
        attribution_text=spec.attribution_text,
        attribution_url=pegel_url,
        status=status,
        discovery_evidence={
            "index_source": "pegel",
            "license": spec.license_id,
            "attribution": spec.attribution_text,
            "attribution_url": pegel_url,
            "market": market,
            "non_authoritative_index_date": row.get("postedAt") or row.get("firstSeenAt"),
            "authoritative_publication_date": False,
        },
    )


def fetch_yubhub(
    client: httpx.Client,
    *,
    store: SourceDiscoveryStore | None = None,
    now: datetime,
    max_requests: int = 6,
    max_records: int = MAX_RUN_RECORDS,
    facets: Sequence[tuple[str, str, str]] = DEFAULT_YUBHUB_FACETS,
    searches: Sequence[tuple[str, dict[str, Any]]] = DEFAULT_YUBHUB_SEARCHES,
    enabled: bool | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
    fixture_session=None,
) -> SourceFetchOutcome:
    """Fixture-only typed REST facet and search pages; no untyped feed transport."""
    spec = FREE_INDEX_SPECS["yubhub"]
    if not is_index_enabled("yubhub", explicit=enabled):
        return SourceFetchOutcome(source="yubhub", enabled=False, skipped_reason="disabled_by_default")
    if (not _fixture_client(client) or (store is not None and not _fixture_store(store))
            or candidate_extractor is not candidate_from_url):
        return SourceFetchOutcome(source="yubhub", enabled=False, skipped_reason="shared_authority_unavailable")
    if _cooldown_active(store, "yubhub", now):
        return SourceFetchOutcome(source="yubhub", enabled=True, skipped_reason="cooldown_active")

    requests_made = 0
    bytes_transferred = 0
    not_modified = 0
    raw_rows = 0
    leads: list[FreeIndexLead] = []
    statuses: Counter[str] = Counter()
    cooldown_applied = False
    last_error: str | None = None

    for region, facet_type, slug in facets:
        if requests_made >= max_requests or raw_rows >= max_records:
            break
        url = f"{YUBHUB_API_BASE}/stats/by-facet/{quote(facet_type, safe='')}/{quote(slug, safe='')}"
        payload, reqs, nbytes, is_304, hit_429, err = _http_get_json(
            client, url, params={"page": 1, "perPage": min(30, max_records - raw_rows)},
            store=store, source="yubhub", now=now,
            default_cooldown_seconds=spec.default_cooldown_seconds,
            yubhub_fixture_session=fixture_session, fixture_region=region,
        )
        requests_made += reqs
        bytes_transferred += nbytes
        if is_304:
            not_modified += 1
            continue
        if hit_429:
            cooldown_applied = True
            last_error = err
            break
        if err:
            if err != "feed_interval_active":
                last_error = err
            if err in {"shared_authority_unavailable", "shared_response_held"}:
                if err == "shared_response_held" and fixture_session.last_confirmed_charge is not None:
                    raw_rows += fixture_session.last_confirmed_charge
                break
            continue
        data = payload.get("data") if isinstance(payload, Mapping) else None
        jobs = data.get("jobs") if isinstance(data, Mapping) else None
        if not isinstance(jobs, list):
            last_error = "malformed_payload"
            continue
        remaining = max(0, max_records - raw_rows)
        raw_rows += len(jobs)
        for item in jobs[:remaining]:
            if not isinstance(item, Mapping):
                statuses["malformed_row"] += 1
                continue
            if not _software_title_hint(str(item.get("title") or "")):
                statuses["filtered_non_software"] += 1
                continue
            try:
                lead = normalize_yubhub_row(item, region=region, feed_url=url, candidate_extractor=candidate_extractor)
            except (ValueError, TypeError, KeyError, OverflowError):
                statuses["malformed_row"] += 1
                continue
            leads.append(lead)
            statuses[lead.status] += 1

    if not cooldown_applied and last_error not in {"shared_authority_unavailable", "shared_response_held"}:
        for region, query_params in searches:
            if requests_made >= max_requests or raw_rows >= max_records:
                break
            params = {**query_params, "page": 1, "perPage": min(30, max_records - raw_rows)}
            url = f"{YUBHUB_API_BASE}/search"
            payload, reqs, nbytes, is_304, hit_429, err = _http_get_json(
                client,
                url,
                params=params,
                store=store,
                source="yubhub",
                now=now,
                default_cooldown_seconds=spec.default_cooldown_seconds,
                yubhub_fixture_session=fixture_session, fixture_region=region,
            )
            requests_made += reqs
            bytes_transferred += nbytes
            if is_304:
                not_modified += 1
                continue
            if hit_429:
                cooldown_applied = True
                last_error = err
                break
            if err:
                last_error = err
                if err in {"shared_authority_unavailable", "shared_response_held"}:
                    if err == "shared_response_held" and fixture_session.last_confirmed_charge is not None:
                        raw_rows += fixture_session.last_confirmed_charge
                    break
                continue
            data = payload.get("data") if isinstance(payload, Mapping) else None
            jobs = data.get("jobs") if isinstance(data, Mapping) else None
            if not isinstance(jobs, list):
                last_error = "malformed_payload"
                continue
            remaining = max(0, max_records - raw_rows)
            raw_rows += len(jobs)
            for item in jobs[:remaining]:
                if not isinstance(item, Mapping):
                    statuses["malformed_row"] += 1
                    continue
                if not _software_title_hint(str(item.get("title") or "")):
                    statuses["filtered_non_software"] += 1
                    continue
                try:
                    lead = normalize_yubhub_row(item, region=region, feed_url=url, candidate_extractor=candidate_extractor)
                except (ValueError, TypeError, KeyError, OverflowError):
                    statuses["malformed_row"] += 1
                    continue
                leads.append(lead)
                statuses[lead.status] += 1

    return SourceFetchOutcome(
        source="yubhub",
        enabled=True,
        requests_made=requests_made,
        bytes_transferred=bytes_transferred,
        not_modified_hits=not_modified,
        raw_rows=raw_rows,
        leads=tuple(leads),
        error=last_error,
        cooldown_applied=cooldown_applied,
        status_counts=dict(sorted(statuses.items())),
    )


def fetch_jobseveryhour(
    client: httpx.Client,
    *,
    store: SourceDiscoveryStore | None = None,
    now: datetime,
    max_requests: int = 3,
    max_records: int = MAX_RUN_RECORDS,
    feeds: Sequence[tuple[str, str]] = DEFAULT_JEH_FEEDS,
    employer_url_resolver: dict[str, str] | None = None,
    max_resolutions: int = 0,
    enabled: bool | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> SourceFetchOutcome:
    """Fetch Jobs Every Hour JSON feeds honoring the strict 1-hour-per-feed limit."""
    spec = FREE_INDEX_SPECS["jobseveryhour"]
    if not is_index_enabled("jobseveryhour", explicit=enabled):
        return SourceFetchOutcome(source="jobseveryhour", enabled=False, skipped_reason="disabled_by_default")
    if (not _fixture_client(client) or (store is not None and not _fixture_store(store))
            or candidate_extractor is not candidate_from_url):
        return SourceFetchOutcome(source="jobseveryhour", enabled=False, skipped_reason="shared_authority_unavailable")
    if not _fixture_resolution_map(employer_url_resolver) or max_resolutions != 0:
        return SourceFetchOutcome(source="jobseveryhour", enabled=False, skipped_reason="shared_authority_unavailable")
    if not _fixture_store(store):
        return SourceFetchOutcome(source="jobseveryhour", enabled=False, skipped_reason="feed_reservation_unavailable")
    if _cooldown_active(store, "jobseveryhour", now):
        return SourceFetchOutcome(source="jobseveryhour", enabled=True, skipped_reason="cooldown_active")

    requests_made = 0
    bytes_transferred = 0
    not_modified = 0
    raw_rows = 0
    leads: list[FreeIndexLead] = []
    statuses: Counter[str] = Counter()
    cooldown_applied = False
    last_error: str | None = None
    skipped_interval = 0

    for region, feed_url in feeds:
        if requests_made >= max_requests or raw_rows >= max_records:
            break
        payload, reqs, nbytes, is_304, hit_429, err = _http_get_json(
            client,
            feed_url,
            store=store,
            source="jobseveryhour",
            now=now,
            default_cooldown_seconds=spec.default_cooldown_seconds,
            min_feed_interval_seconds=spec.min_feed_interval_seconds,
            honor_feed_interval=True,
        )
        requests_made += reqs
        bytes_transferred += nbytes
        if err == "feed_interval_active":
            skipped_interval += 1
            continue
        if is_304:
            not_modified += 1
            continue
        if hit_429:
            cooldown_applied = True
            last_error = err
            break
        if err:
            last_error = err
            continue
        jobs = payload.get("jobs") if isinstance(payload, Mapping) else None
        if not isinstance(jobs, list):
            last_error = "malformed_payload"
            continue
        remaining = max(0, max_records - raw_rows)
        raw_rows += len(jobs)
        for item in jobs[:remaining]:
            if not isinstance(item, Mapping):
                statuses["malformed_row"] += 1
                continue
            if not _software_title_hint(str(item.get("title") or "")):
                statuses["filtered_non_software"] += 1
                continue
            try:
                lead = normalize_jeh_row(
                    item, region=region, feed_url=feed_url,
                    candidate_extractor=candidate_extractor,
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                statuses["malformed_row"] += 1
                continue
            leads.append(lead)
            statuses[lead.status] += 1

    skipped_reason = "feed_interval_active" if (not requests_made and skipped_interval > 0) else None
    return SourceFetchOutcome(
        source="jobseveryhour",
        enabled=True,
        requests_made=requests_made,
        bytes_transferred=bytes_transferred,
        not_modified_hits=not_modified,
        raw_rows=raw_rows,
        leads=tuple(leads),
        skipped_reason=skipped_reason,
        error=last_error,
        cooldown_applied=cooldown_applied,
        status_counts=dict(sorted(statuses.items())),
    )


def fetch_pegel(
    client: httpx.Client,
    *,
    store: SourceDiscoveryStore | None = None,
    now: datetime,
    max_requests: int = 4,
    max_records: int = MAX_RUN_RECORDS,
    markets: Sequence[str] = DEFAULT_PEGEL_MARKETS,
    posted_within: str = "7d",
    enabled: bool | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
    fixture_session=None,
) -> SourceFetchOutcome:
    """Fetch Pegel CC0 public job facts across European city markets."""
    spec = FREE_INDEX_SPECS["pegel"]
    if not is_index_enabled("pegel", explicit=enabled):
        return SourceFetchOutcome(source="pegel", enabled=False, skipped_reason="disabled_by_default")
    if (not _fixture_client(client) or (store is not None and not _fixture_store(store))
            or candidate_extractor is not candidate_from_url):
        return SourceFetchOutcome(source="pegel", enabled=False, skipped_reason="shared_authority_unavailable")
    if _cooldown_active(store, "pegel", now):
        return SourceFetchOutcome(source="pegel", enabled=True, skipped_reason="cooldown_active")

    requests_made = 0
    bytes_transferred = 0
    not_modified = 0
    raw_rows = 0
    leads: list[FreeIndexLead] = []
    statuses: Counter[str] = Counter()
    cooldown_applied = False
    last_error: str | None = None

    for market in markets:
        if requests_made >= max_requests or raw_rows >= max_records:
            break
        url = f"{PEGEL_BASE}/api/v1/jobs"
        params = {
            "market": market,
            "role": "software-engineering",
            "postedWithin": posted_within,
            "page": 1,
            "pageSize": min(100, max_records - raw_rows),
        }
        payload, reqs, nbytes, is_304, hit_429, err = _http_get_json(
            client,
            url,
            params=params,
            store=store,
            source="pegel",
            now=now,
            default_cooldown_seconds=spec.default_cooldown_seconds,
            pegel_fixture_session=fixture_session,
        )
        requests_made += reqs
        bytes_transferred += nbytes
        if is_304:
            not_modified += 1
            continue
        if hit_429:
            cooldown_applied = True
            last_error = err
            break
        if err == "not_found_404":
            statuses["market_not_public"] += 1
            continue
        if err:
            last_error = err
            if err in {"shared_authority_unavailable", "shared_response_held"}:
                if err == "shared_response_held" and fixture_session.last_confirmed_charge is not None:
                    raw_rows += fixture_session.last_confirmed_charge
                break
            continue
        jobs = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(jobs, list):
            last_error = "malformed_payload"
            continue
        remaining = max(0, max_records - raw_rows)
        raw_rows += len(jobs)
        version = payload.get("publicationEligibilityVersion")
        pagination = payload.get("pagination")
        if (type(version) is not int or version != 1 or type(pagination) is not dict
                or not all(type(pagination.get(key)) is int for key in ("page", "pageSize", "totalCount", "totalPages"))):
            last_error = "unproven_publication_contract"
            continue
        for item in jobs[:remaining]:
            if not isinstance(item, Mapping):
                statuses["malformed_row"] += 1
                continue
            if not _software_title_hint(str(item.get("title") or "")):
                statuses["filtered_non_software"] += 1
                continue
            try:
                lead = normalize_pegel_row(
                    item,
                    region="europe",
                    market=market,
                    publication_eligibility_version=version,
                    candidate_extractor=candidate_extractor,
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                statuses["malformed_row"] += 1
                continue
            leads.append(lead)
            statuses[lead.status] += 1

    return SourceFetchOutcome(
        source="pegel",
        enabled=True,
        requests_made=requests_made,
        bytes_transferred=bytes_transferred,
        not_modified_hits=not_modified,
        raw_rows=raw_rows,
        leads=tuple(leads),
        error=last_error,
        cooldown_applied=cooldown_applied,
        status_counts=dict(sorted(statuses.items())),
    )


def _fixture_request_key(lead: FreeIndexLead) -> tuple[Any, ...] | None:
    if lead.ats_candidate is None:
        return None
    return (
        lead.ats_candidate.get("source"), lead.ats_candidate.get("target_identity"),
        lead.provider_posting_id, lead.external_path,
        json.dumps(lead.ats_candidate.get("coordinates"), sort_keys=True),
    )


def _hold_conflicting_employer_hints(leads: Sequence[FreeIndexLead]) -> list[FreeIndexLead]:
    """No ambiguous index-supplied label may become authoritative fixture metadata."""
    employer_labels: dict[tuple[Any, ...], set[str]] = {}
    for lead in leads:
        key = _fixture_request_key(lead)
        if lead.status == "ready_for_verification" and key is not None:
            employer_labels.setdefault(key, set()).add(lead.employer)
    conflicts = {key for key, labels in employer_labels.items() if len(labels) > 1}
    return [
        replace(lead, status="deferred_conflicting_employer_hint")
        if lead.status == "ready_for_verification" and _fixture_request_key(lead) in conflicts else lead
        for lead in leads
    ]


def deduplicate_leads(
    leads: Sequence[FreeIndexLead],
    *,
    prior_seen_keys: set[str] | None = None,
) -> tuple[list[FreeIndexLead], int, int]:
    """Deduplicate leads across all sources and against previously seen canonical keys."""
    seen: set[str] = set(prior_seen_keys or ())
    unique: list[FreeIndexLead] = []
    cross_dupes = 0
    prior_dupes = 0
    prior = prior_seen_keys or set()

    for lead in _hold_conflicting_employer_hints(leads):
        key = lead.canonical_dedupe_key()
        if key in prior:
            prior_dupes += 1
            continue
        if key in seen:
            cross_dupes += 1
            continue
        seen.add(key)
        unique.append(lead)
    return unique, cross_dupes, prior_dupes


def _validate_brief_for_region(region: str, brief: SearchBrief | None) -> None:
    if region == "europe" and brief is not None and not approved_europe_brief(brief):
        raise ValueError("europe verification requires an approved Europe SearchBrief")


def verify_free_index_leads(
    leads: Sequence[FreeIndexLead],
    *,
    client: httpx.Client,
    now: datetime,
    us_brief: SearchBrief | None = None,
    europe_brief: SearchBrief | None = None,
    max_employer_requests: int = MAX_RUN_REQUESTS,
    max_age_hours: int = MAX_AGE_HOURS,
) -> list[VerificationOutcome]:
    """Exercise the core and matcher only on trusted synthetic transports; not admission or delivery."""
    if not _fixture_client(client):
        raise ValueError("shared employer authority unavailable")
    _validate_brief_for_region("europe", europe_brief)
    outcomes: list[VerificationOutcome] = []
    employer_requests_used = 0
    bytes_by_url: dict[str, int] = {}
    observations = {}

    class _CountingTransport(httpx.BaseTransport):
        def __init__(self, inner: httpx.BaseTransport) -> None:
            self._inner = inner

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            resp = self._inner.handle_request(request)
            resp.read()
            bytes_by_url[str(request.url)] = bytes_by_url.get(str(request.url), 0) + len(resp.content)
            return resp

    counting_client = httpx.Client(
        transport=_CountingTransport(client._transport),
        timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
        trust_env=False,
    )
    try:
        for lead in _hold_conflicting_employer_hints(leads):
            if lead.status != "ready_for_verification":
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=str(lead.ats_candidate["source"]) if lead.ats_candidate else None,
                        verification_status=lead.status,
                        freshness_status=None,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=0,
                        bytes_transferred=0,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        discovery_evidence=lead.discovery_evidence,
                    )
                )
                continue

            assert lead.ats_candidate is not None
            ats_source = str(lead.ats_candidate["source"])
            if ats_source not in CORE_DETAIL_PROVIDERS:
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=ats_source,
                        verification_status="deferred_unsupported_provider",
                        freshness_status=None,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=0,
                        bytes_transferred=0,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        discovery_evidence=lead.discovery_evidence,
                    )
                )
                continue

            request_key = (_fixture_request_key(lead), lead.employer)
            cached = observations.get(request_key)
            if cached is None and employer_requests_used >= max_employer_requests:
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=ats_source,
                        verification_status="deferred_budget_exhausted",
                        freshness_status=None,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=0,
                        bytes_transferred=0,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        discovery_evidence=lead.discovery_evidence,
                    )
                )
                continue

            before_bytes = sum(bytes_by_url.values())
            origin = DiscoveryOrigin(lead.origin_source, lead.record_id, lead.discovery_evidence)
            if cached is not None:
                observed = replace(cached, origin=origin, employer_requests=0)
            else:
                observed = observe_exact_core_posting(
                    ExactPostingRequest(
                        ats_candidate=lead.ats_candidate,
                        employer_name=lead.employer,
                        provider_posting_id=lead.provider_posting_id,
                        external_path=lead.external_path,
                    ),
                    origin=origin, client=counting_client, now=now,
                )
                if observed.job is not None or observed.status == "closed_at_employer":
                    observations[request_key] = observed
            after_bytes = sum(bytes_by_url.values())
            employer_requests_used += observed.employer_requests
            req_bytes = after_bytes - before_bytes

            if observed.job is None:
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=ats_source,
                        verification_status=observed.status,
                        freshness_status=None,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=observed.employer_requests,
                        bytes_transferred=req_bytes,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        discovery_evidence=observed.origin.evidence,
                        error=observed.error,
                    )
                )
                continue

            # Keep non-authoritative provenance cleanly separate from employer facts.
            enriched_job = observed.job.model_copy(
                update={
                    "raw_metadata": {
                        **(observed.job.raw_metadata or {}),
                        "free_index_discovery": {
                            **observed.origin.evidence,
                            "index_record_id": observed.origin.record_id,
                            "authoritative_publication_date": False,
                        },
                    }
                }
            )
            freshness = observed.freshness_status
            if freshness != "fresh_72h":
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=ats_source,
                        verification_status=freshness or "unknown_posting_age",
                        freshness_status=freshness,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=observed.employer_requests,
                        bytes_transferred=req_bytes,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        job=enriched_job,
                        discovery_evidence=observed.origin.evidence,
                    )
                )
                continue

            brief = us_brief if lead.region == "us" else europe_brief
            if brief is None:
                outcomes.append(
                    VerificationOutcome(
                        origin_source=lead.origin_source,
                        record_id=lead.record_id,
                        region=lead.region,
                        ats_source=ats_source,
                        verification_status="deferred_missing_brief",
                        freshness_status=freshness,
                        match_decision=None,
                        match_reasons=(),
                        employer_requests=observed.employer_requests,
                        bytes_transferred=req_bytes,
                        attribution_text=lead.attribution_text,
                        attribution_url=lead.attribution_url,
                        job=enriched_job,
                        discovery_evidence=observed.origin.evidence,
                    )
                )
                continue

            match = match_job(enriched_job, brief)
            eligible = match.decision == MatchDecision.STRONG_MATCH
            status = "fixture_strong_match" if eligible else f"brief_{match.decision.value}"
            reasons = match.matched_reasons if eligible else match.rejection_reasons
            outcomes.append(
                VerificationOutcome(
                    origin_source=lead.origin_source,
                    record_id=lead.record_id,
                    region=lead.region,
                    ats_source=ats_source,
                    verification_status=status,
                    freshness_status=freshness,
                    match_decision=match.decision.value,
                    match_reasons=tuple(reasons),
                    employer_requests=observed.employer_requests,
                    bytes_transferred=req_bytes,
                    attribution_text=lead.attribution_text,
                    attribution_url=lead.attribution_url,
                    job=enriched_job,
                    match=match,
                    discovery_evidence=observed.origin.evidence,
                )
            )
    finally:
        counting_client.close()
    return outcomes


def run_free_index_pipeline(
    *,
    index_client: httpx.Client,
    employer_client: httpx.Client,
    now: datetime,
    store: SourceDiscoveryStore | None = None,
    us_brief: SearchBrief | None = None,
    europe_brief: SearchBrief | None = None,
    enabled_sources: Mapping[str, bool] | None = None,
    prior_seen_keys: set[str] | None = None,
    max_index_requests: int = MAX_RUN_REQUESTS,
    max_index_records: int = MAX_RUN_RECORDS,
    max_employer_requests: int = MAX_RUN_REQUESTS,
    jeh_employer_url_resolver: dict[str, str] | None = None,
    jeh_max_resolutions: int = 0,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> FreeIndexRunReport:
    """Run explicitly requested fixture adapters; no live source or delivery authorization."""
    if (candidate_extractor is not candidate_from_url
            or not _fixture_resolution_map(jeh_employer_url_resolver) or jeh_max_resolutions != 0):
        raise ValueError("fixture callbacks unavailable")
    flags = enabled_sources or {}
    if (any(is_index_enabled(source, explicit=flags.get(source)) for source in FREE_INDEX_SPECS)
            and not (_fixture_client(index_client) and _fixture_client(employer_client))):
        raise ValueError("shared index and employer authority unavailable")
    remaining_reqs = max(0, max_index_requests)
    remaining_recs = max(0, max_index_records)
    outcomes: list[SourceFetchOutcome] = []

    fetchers: list[tuple[str, Callable[[int, int], SourceFetchOutcome]]] = [
        (
            "yubhub",
            lambda r, n: fetch_yubhub(
                index_client,
                store=store,
                now=now,
                max_requests=min(6, r),
                max_records=n,
                enabled=flags.get("yubhub"),
                candidate_extractor=candidate_extractor,
            ),
        ),
        (
            "pegel",
            lambda r, n: fetch_pegel(
                index_client,
                store=store,
                now=now,
                max_requests=min(4, r),
                max_records=n,
                enabled=flags.get("pegel"),
                candidate_extractor=candidate_extractor,
            ),
        ),
        (
            "jobseveryhour",
            lambda r, n: fetch_jobseveryhour(
                index_client,
                store=store,
                now=now,
                max_requests=min(3, r),
                max_records=n,
                employer_url_resolver=jeh_employer_url_resolver,
                max_resolutions=jeh_max_resolutions,
                enabled=flags.get("jobseveryhour"),
                candidate_extractor=candidate_extractor,
            ),
        ),
    ]

    all_leads: list[FreeIndexLead] = []
    for source, fn in fetchers:
        try:
            outcome = fn(remaining_reqs, remaining_recs)
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            outcome = SourceFetchOutcome(
                source=source,
                enabled=is_index_enabled(source, explicit=flags.get(source)),
                error=f"unexpected_error:{type(exc).__name__}",
            )
        outcomes.append(outcome)
        remaining_reqs = max(0, remaining_reqs - outcome.requests_made)
        remaining_recs = max(0, remaining_recs - outcome.raw_rows)
        all_leads.extend(outcome.leads)

    unique_leads, cross_dupes, prior_dupes = deduplicate_leads(
        all_leads, prior_seen_keys=prior_seen_keys
    )
    verification = verify_free_index_leads(
        unique_leads,
        client=employer_client,
        now=now,
        us_brief=us_brief,
        europe_brief=europe_brief,
        max_employer_requests=max_employer_requests,
    ) if unique_leads else []

    rejection_counts: Counter[str] = Counter()
    by_source: dict[str, dict[str, Any]] = {}
    by_region: dict[str, dict[str, int]] = {}
    attributions: list[dict[str, str]] = []
    seen_attr: set[str] = set()

    for outcome in outcomes:
        spec = FREE_INDEX_SPECS[outcome.source]
        by_source[outcome.source] = {
            "enabled": outcome.enabled,
            "license": spec.license_id,
            "terms_status": spec.terms_status,
            "index_requests": outcome.requests_made,
            "index_bytes": outcome.bytes_transferred,
            "not_modified_hits": outcome.not_modified_hits,
            "raw_rows": outcome.raw_rows,
            "leads": len(outcome.leads),
            "fixture_strong_match": 0,
            "employer_requests": 0,
            "employer_bytes": 0,
            "cooldown_applied": outcome.cooldown_applied,
            "skipped_reason": outcome.skipped_reason,
            "error": outcome.error,
        }
        if outcome.leads and outcome.source not in seen_attr:
            seen_attr.add(outcome.source)
            attributions.append(
                {
                    "source": outcome.source,
                    "credit": spec.attribution_text,
                    "url": spec.attribution_url,
                    "license": spec.license_id,
                }
            )

    fixture_strong_match = 0
    for item in verification:
        src_bucket = by_source.setdefault(item.origin_source, {})
        src_bucket["employer_requests"] = src_bucket.get("employer_requests", 0) + item.employer_requests
        src_bucket["employer_bytes"] = src_bucket.get("employer_bytes", 0) + item.bytes_transferred
        reg_bucket = by_region.setdefault(item.region, {"leads": 0, "fixture_strong_match": 0, "rejected_or_deferred": 0})
        reg_bucket["leads"] += 1
        if item.verification_status == "fixture_strong_match":
            fixture_strong_match += 1
            src_bucket["fixture_strong_match"] = src_bucket.get("fixture_strong_match", 0) + 1
            reg_bucket["fixture_strong_match"] += 1
        else:
            rejection_counts[item.verification_status] += 1
            reg_bucket["rejected_or_deferred"] += 1

    for src_bucket in by_source.values():
        total_reqs = src_bucket.get("index_requests", 0) + src_bucket.get("employer_requests", 0)
        src_bucket["fixture_strong_match_yield_per_request"] = (
            round(src_bucket.get("fixture_strong_match", 0) / total_reqs, 4) if total_reqs > 0 else 0.0
        )

    return FreeIndexRunReport(
        source_outcomes=tuple(outcomes),
        total_raw_rows=sum(o.raw_rows for o in outcomes),
        total_leads=len(all_leads),
        unique_leads=len(unique_leads),
        duplicates_suppressed=cross_dupes,
        prior_seen_suppressed=prior_dupes,
        index_requests=sum(o.requests_made for o in outcomes),
        index_bytes=sum(o.bytes_transferred for o in outcomes),
        employer_requests=sum(v.employer_requests for v in verification),
        employer_bytes=sum(v.bytes_transferred for v in verification),
        fixture_strong_match=fixture_strong_match,
        verification_outcomes=tuple(verification),
        rejection_counts=dict(sorted(rejection_counts.items())),
        by_source=by_source,
        by_region=by_region,
        attributions=tuple(attributions),
    )


def sanitize_error_token(value: str | None) -> str | None:
    """Restrict error strings to safe tokens (no URLs or query parameters)."""
    if not value:
        return None
    return "redacted_error"
