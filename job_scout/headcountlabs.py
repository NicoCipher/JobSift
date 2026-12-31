"""Role-first job discovery via the Headcount Labs REST API (free plan, default-off).

This module discovers candidate employer/ATS postings from Headcount Labs and passes
individual leads to the supplied production job verifier. Canonical ATS board
coordinates remain secondary fallback evidence for the existing admission queue. It never treats Headcount Labs timestamps (``source_posted_at``,
``first_seen_at``, ``job_first_seen_at``, ``last_completed_fetch_at``, ``curated_at``,
or ``job_updated_at``) as proof of employer publication.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from job_scout.breezy_identity import breezy_canonical_url, exact_breezy_coordinates
from job_scout.europe_brief_policy import EUROPE_REGION_COUNTRIES, explicit_europe_countries
from job_scout.gem_identity import exact_gem_coordinates
from job_scout.normalization.core import normalize_title
from job_scout.personio_identity import exact_personio_coordinates, personio_page_url
from job_scout.pinpoint_identity import exact_pinpoint_coordinates, pinpoint_url
from job_scout.recruitee_identity import (
    exact_recruitee_coordinates,
    numeric_id,
    recruitee_canonical_url,
)
from job_scout.search_brief import SearchBrief, load_search_brief
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.teamtailor_identity import exact_teamtailor_coordinates, teamtailor_canonical_url
from job_scout.workable_identity import (
    exact_workable_coordinates,
    exact_workable_shortlink_code,
    workable_canonical_url,
)

HEADCOUNTLABS_API_BASE = "https://api.headcountlabs.com"
HEADCOUNTLABS_DISCOVERY_SOURCE = "headcountlabs"
HEADCOUNTLABS_ATTRIBUTION = "Data discovered via Headcount Labs (ODbL 1.0)"
HEADCOUNTLABS_USER_AGENT = "JobSift-SourceDiscovery/1.0 (+https://github.com/NicoCipher/JobSift)"

FREE_TIER_RECORD_ALLOWANCE = 100_000
MONTHLY_RECORD_CAP = 90_000
DAILY_REQUEST_CAP = 1_000
MIN_REQUEST_INTERVAL_SECONDS = 1.0
DEFAULT_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 86_400
MAX_COUNTRIES_PER_QUERY = 10
MAX_JOBS_PAGE_LIMIT = 250
# Role-first discovery consumes employer/location/identity facts, never HCL
# descriptions. Request complete postings, including sibling contradictions.
LEAD_LIST_FIELDS = (
    "job_id", "currentness", "stale", "employer_name", "title",
    "work_arrangement", "locations", "postings",
)
LEAD_LIST_PROJECTION = ",".join(LEAD_LIST_FIELDS)
MAX_TITLE_ADVANCED_LENGTH = 200  # stricter published Boolean query-language contract

BUDGET_CURSOR_ID = "__budget__"
COOLDOWN_CURSOR_ID = "__cooldown__"
REGION_TURN_CURSOR_ID = "__region_turn__"
DEFAULT_US_BRIEF_PATH = Path("config/search_briefs/taiwo_software_remote_us_v3.json")

# Headcount Labs country filter expects exact two-letter ISO codes (max 10 per call).
US_REGION_COUNTRIES: tuple[str, ...] = ("US",)

# Narrow software-role title filter for pre-filtering Headcount Labs volume without
# broad slow q= searches. Official matching still runs deterministically on ATS data.
DEFAULT_SOFTWARE_TITLE_QUERY = (
    '("software" OR "backend" OR "frontend" OR "full stack" OR "fullstack" OR '
    '"application" OR "web" OR "mobile" OR "ios" OR "android" OR "platform") '
    'AND ("engineer" OR "developer")'
)

_KEY_PLACEHOLDER_RE = re.compile(r"^\$\{.+\}$")
_UNAVAILABLE_CHECK_RESULTS = frozenset({"closed", "broken"})
_COUNTRY_NAME_TO_ISO: dict[str, str] = {
    "united states": "US",
    "usa": "US",
    "us": "US",
    "austria": "AT",
    "belgium": "BE",
    "bulgaria": "BG",
    "croatia": "HR",
    "cyprus": "CY",
    "czechia": "CZ",
    "czech republic": "CZ",
    "denmark": "DK",
    "estonia": "EE",
    "finland": "FI",
    "france": "FR",
    "germany": "DE",
    "greece": "GR",
    "hungary": "HU",
    "iceland": "IS",
    "ireland": "IE",
    "italy": "IT",
    "latvia": "LV",
    "lithuania": "LT",
    "luxembourg": "LU",
    "malta": "MT",
    "netherlands": "NL",
    "norway": "NO",
    "poland": "PL",
    "portugal": "PT",
    "romania": "RO",
    "serbia": "RS",
    "slovakia": "SK",
    "slovenia": "SI",
    "spain": "ES",
    "sweden": "SE",
    "switzerland": "CH",
    "ukraine": "UA",
    "united kingdom": "GB",
    "uk": "GB",
}


class HeadcountLabsStopError(RuntimeError):
    """Raised when Headcount Labs discovery must halt safely without retrying."""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        http_status: int | None = None,
        code: str | None = None,
        limit_scope: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.http_status = http_status
        self.code = code
        self.limit_scope = limit_scope
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class HeadcountLabsLead:
    """Normalized role-first lead extracted from one Headcount Labs job record."""

    job_id: str
    region: str
    employer_name: str
    title: str
    source_platform: str
    discovered_url: str | None
    ats_candidate: dict[str, Any] | None
    rejection_reason: str | None
    attribution: str = HEADCOUNTLABS_ATTRIBUTION
    provider_posting_id: str | None = None
    external_path: str | None = None
    source_url_field: str | None = None
    source_posting_evidence: dict[str, Any] = field(default_factory=dict)
    private_review_url: str | None = field(default=None, repr=False)


def _digest_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _lead_resume_key(lead: HeadcountLabsLead) -> str:
    """Hash the complete normalized lead; never persist the source payload."""
    return _digest_json(asdict(lead))


def is_enabled(explicit: bool | None = None) -> bool:
    """Headcount Labs discovery is strictly opt-in and defaults off."""
    if explicit is True:
        return True
    if explicit is False:
        return False
    return os.environ.get("JOBSIFT_HEADCOUNTLABS_ENABLED", "").strip().lower() == "true"


def shared_index_guard_requested() -> bool:
    # Malformed opt-in values hold rather than silently using legacy routing.
    return os.getenv("JOBSIFT_SHARED_INDEX_GUARD", "").strip().lower() not in {"", "false"}


def resolve_api_key(explicit: str | None = None) -> str | None:
    """Return a validated API key without ever returning placeholders or logging it."""
    raw = explicit if explicit is not None else os.environ.get("HEADCOUNTLABS_API_KEY", "")
    key = raw.strip()
    if not key or _KEY_PLACEHOLDER_RE.fullmatch(key):
        return None
    if any(ch.isspace() for ch in key):
        return None
    return key


def unwrap_field(value: Any) -> Any:
    """Unwrap Headcount Labs ``{state, value}`` envelopes without inventing unknowns."""
    if isinstance(value, dict) and isinstance(value.get("state"), str):
        if value.get("state") in {"known", "derived"}:
            return value.get("value")
        return None
    return value


def _utc_month_key(now: datetime) -> str:
    aware = now.astimezone(UTC)
    return f"{aware.year:04d}-{aware.month:02d}"


def _utc_usage_window(now: datetime) -> tuple[str, str]:
    """Return inclusive UTC month start and exclusive tomorrow UTC (<= 31 days)."""
    aware = now.astimezone(UTC)
    month_start = datetime(aware.year, aware.month, 1, tzinfo=UTC)
    tomorrow_start = datetime(aware.year, aware.month, aware.day, tzinfo=UTC) + timedelta(days=1)
    max_to = month_start + timedelta(days=31)
    window_end = min(tomorrow_start, max_to)
    return (
        month_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _chunk_countries(countries: Sequence[str], size: int = MAX_COUNTRIES_PER_QUERY) -> tuple[tuple[str, ...], ...]:
    cleaned = tuple(code.strip().upper() for code in countries if code.strip())
    return tuple(cleaned[idx : idx + size] for idx in range(0, len(cleaned), size))


def _countries_from_brief(brief: SearchBrief | None, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if brief is None or not brief.target_market.countries:
        return fallback
    codes: list[str] = []
    for name in brief.target_market.countries:
        normalized = name.strip().casefold()
        iso = _COUNTRY_NAME_TO_ISO.get(normalized)
        if iso is None and len(normalized) == 2 and normalized.isalpha():
            iso = normalized.upper()
        if iso and iso not in codes:
            codes.append(iso)
    return tuple(codes) if codes else fallback


def build_title_advanced(brief: SearchBrief | None = None) -> str:
    """Honor the stricter 200-character Boolean language contract.

    Discovery may broaden a title query but the authoritative matcher always
    applies the full SearchBrief to the employer's official posting.
    """
    if brief is None or not brief.target_roles:
        return DEFAULT_SOFTWARE_TITLE_QUERY

    def phrase(value: str) -> str:
        return " ".join(value.replace('"', " ").replace("\\", " ").split()).casefold()

    def group(values: Iterable[str]) -> str:
        return "(" + " OR ".join(f'"{value}"' for value in dict.fromkeys(values)) + ")"

    roles = list(dict.fromkeys(phrase(role) for role in brief.target_roles if phrase(role)))
    if not roles:
        return DEFAULT_SOFTWARE_TITLE_QUERY
    exact = group(roles)
    if len(exact) <= MAX_TITLE_ADVANCED_LENGTH:
        return exact

    # Software-role briefs share a suffix. Factor the common suffix out of the
    # OR list rather than silently dropping any configured role phrase.
    parts = [role.rsplit(" ", 1) for role in roles]
    if all(len(part) == 2 and part[1] in {"engineer", "developer"} for part in parts):
        compact = group(part[0] for part in parts) + " AND " + group(part[1] for part in parts)
        if len(compact) <= MAX_TITLE_ADVANCED_LENGTH:
            return compact

    # For a different long brief, choose a word cover: every configured role
    # must still satisfy at least one positive word. This broadens discovery,
    # not delivery eligibility. If no bounded cover exists, fail explicitly.
    remaining = [set(re.findall(r"[a-z0-9_-]+", role)) for role in roles]
    selected = []
    while remaining:
        candidates = set().union(*remaining)
        if not candidates:
            raise ValueError("Headcount role cannot be represented by a positive title word")
        token = max(candidates, key=lambda word: (sum(word in row for row in remaining), len(word), word))
        selected.append(token)
        remaining = [row for row in remaining if token not in row]
    compact = group(selected)
    if len(compact) > MAX_TITLE_ADVANCED_LENGTH:
        raise ValueError("Headcount title brief requires more than one bounded query")
    return compact


def _parse_retry_after(raw: str | None, now: datetime) -> int:
    if raw is None or not raw.strip():
        return DEFAULT_COOLDOWN_SECONDS
    text = raw.strip()
    if text.isdigit():
        return min(max(int(text), 1), MAX_COOLDOWN_SECONDS)
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SECONDS
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = int((dt.astimezone(UTC) - now.astimezone(UTC)).total_seconds())
    return min(max(delta, 1), MAX_COOLDOWN_SECONDS)


def _safe_int_header(headers: httpx.Headers, name: str) -> int | None:
    raw = headers.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _default_candidate_extractor(url: str) -> dict[str, Any] | None:
    from job_scout.source_discovery import candidate_from_url

    return candidate_from_url(url)


def _record_countries(record: dict[str, Any]) -> set[str]:
    locs = unwrap_field(record.get("locations"))
    if not isinstance(locs, list):
        return set()
    countries: set[str] = set()
    for raw_loc in locs:
        loc = unwrap_field(raw_loc)
        if not isinstance(loc, dict):
            continue
        code = loc.get("country")
        if isinstance(code, str) and code.strip():
            countries.add(code.strip().upper())
    return countries


def _record_matches_title(title: str, brief: SearchBrief | None) -> bool:
    if not title:
        return False
    lowered = title.casefold()
    if brief is not None and brief.target_roles:
        # Preserve the existing broad discovery hints, but never prefilter a
        # configured role which the authoritative title matcher would admit.
        normalized = normalize_title(title)
        role_hits = any(
            role.casefold() in lowered or bool(
                (normalized_role := normalize_title(role)) and normalized_role in normalized
            )
            for role in brief.target_roles if role.strip()
        )
        if not role_hits:
            # Accept core software-engineering stems so narrower title variants still flow
            # to authoritative ATS matching.
            role_hits = any(
                stem in lowered
                for stem in (
                    "software engineer",
                    "software developer",
                    "backend",
                    "frontend",
                    "full stack",
                    "fullstack",
                    "application developer",
                    "web developer",
                    "mobile engineer",
                    "ios engineer",
                    "android engineer",
                    "platform engineer",
                )
            )
        return role_hits
    return any(
        stem in lowered
        for stem in (
            "software engineer",
            "software developer",
            "backend",
            "frontend",
            "full stack",
            "fullstack",
            "application developer",
            "web developer",
            "mobile engineer",
            "ios engineer",
            "android engineer",
            "platform engineer",
        )
    )


def _workable_candidate(url: str) -> dict[str, Any] | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme not in {"http", "https"} or host != "apply.workable.com":
        return None
    parts = [unquote(seg) for seg in parsed.path.split("/") if seg]
    if len(parts) >= 3 and parts[1] == "j" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", parts[0]) and re.fullmatch(r"[A-Za-z0-9]+", parts[2]):
        board = parts[0].casefold()
        return {
            "target_identity": f"workable:{board}",
            "source": "workable",
            "coordinates": {"board": board},
            "company_hint": board,
        }
    return None


def extract_posting_coordinates(
    url: str,
    ats_candidate: dict[str, Any],
    *,
    source_posting_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract exact provider posting ID and optional Workday external_path from an official ATS URL."""
    parsed = urlsplit(url)
    parts = [unquote(seg) for seg in parsed.path.split("/") if seg]
    source = str(ats_candidate.get("source") or "")
    posting_id: str | None = source_posting_id.strip() if isinstance(source_posting_id, str) and source_posting_id.strip() else None
    external_path: str | None = None

    if source == "greenhouse":
        if len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            posting_id = str(int(parts[2]))
    elif source == "smartrecruiters":
        if len(parts) >= 2:
            token = parts[1].split("-", 1)[0]
            if token.isdigit():
                posting_id = token
    elif source in {"ashby", "lever"}:
        if len(parts) >= 2 and parts[1].strip():
            posting_id = parts[1].strip()
    elif source == "workable":
        if len(parts) >= 3 and parts[1] == "j" and parts[2].strip():
            posting_id = parts[2].strip()
    elif source == "workday":
        raw_path = parsed.path.removesuffix("/apply")
        job_idx = raw_path.find("/job/")
        if job_idx != -1:
            candidate_path = raw_path[job_idx:]
            if candidate_path.startswith("/job/") and "?" not in candidate_path and "#" not in candidate_path:
                external_path = candidate_path
                tail = unquote(candidate_path.rsplit("/", 1)[-1])
                if posting_id is None and "_" in tail:
                    posting_id = tail.rsplit("_", 1)[-1].strip() or None
    return posting_id, external_path


def _posting_evidence(
    record: dict[str, Any],
    posting: dict[str, Any] | None,
    *,
    url: str | None,
    url_field: str | None,
) -> dict[str, Any]:
    """Capture non-authoritative discovery metadata without treating it as publication proof."""
    evidence: dict[str, Any] = {
        "headcountlabs_job_id": str(record.get("job_id") or "").strip(),
        "attribution": HEADCOUNTLABS_ATTRIBUTION,
        "discovered_url": url,
        "source_url_field": url_field,
        "authoritative_publication_proof": False,
        "observed_country_codes": sorted(
            code for code in _record_countries(record) if re.fullmatch(r"[A-Z]{2}", code)
        )[:40],
        "observed_work_arrangement": (
            arrangement if isinstance(arrangement := unwrap_field(record.get("work_arrangement")), str)
            and arrangement in {"remote", "hybrid", "onsite", "on_site"} else None
        ),
    }
    if posting is not None and posting.get("source") in {"gem", "pinpoint", "teamtailor", "breezy", "workable", "recruitee", "personio"}:
        evidence["observed_currentness"] = record.get("currentness")
        evidence["observed_stale"] = record.get("stale")
    if posting is not None and posting.get("source") == "ashby":
        # A contradictory index observation must not be silently downgraded
        # to "acceptance unknown" in an optional private Review handoff.
        siblings = record.get("postings")
        if isinstance(siblings, list):
            for sibling in siblings:
                if not isinstance(sibling, dict) or sibling.get("source") != "ashby":
                    continue
                if sibling is not posting:
                    # Other Ashby vacancies in a mixed record do not withdraw
                    # this vacancy. Compare the exact tenant/path, not board or index ID.
                    def coordinates(value):
                        for name in ("application_url", "posting_url"):
                            candidate = unwrap_field(value.get(name))
                            if isinstance(candidate, str) and len(candidate) <= 2048:
                                try:
                                    parsed = urlsplit(candidate)
                                except ValueError:
                                    continue
                                if parsed.scheme == "https" and parsed.netloc == "jobs.ashbyhq.com":
                                    return parsed.path.removesuffix("/application")
                        return None

                    original = coordinates(posting)
                    if original is None or original != coordinates(sibling):
                        continue
                status = sibling.get("posting_status")
                check = sibling.get("latest_application_check")
                result = check.get("result") if isinstance(check, dict) else None
                if (isinstance(status, str) and status != "listed") or (
                    isinstance(result, str) and result in _UNAVAILABLE_CHECK_RESULTS
                ):
                    evidence["known_index_contradiction"] = True
                    break
    if posting is not None:
        evidence.update(
            {
                "source_platform": str(posting.get("source") or "unknown"),
                "source_posting_id": posting.get("source_posting_id"),
                "posting_status": posting.get("posting_status"),
                "source_posted_at": posting.get("source_posted_at"),
                "first_seen_at": posting.get("first_seen_at"),
                "last_completed_fetch_at": posting.get("last_completed_fetch_at"),
                "latest_application_check": posting.get("latest_application_check"),
            }
        )
    return evidence


def _gem_private_url(posting):
    """Require exact unambiguous provider URLs and compatible source identity."""
    if posting.get("source") != "gem":
        return None
    urls = [
        value for field in ("application_url", "posting_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    if urls and all(isinstance(url, str) and url == urls[0] for url in urls):
        url = urls[0]
        coordinates = exact_gem_coordinates(url)
        if coordinates is not None and posting.get("source_posting_id") in (None, coordinates[1]):
            return url
    return None


def _pinpoint_private_url(posting):
    """Both advertised URLs must resolve to the same exact posting variant."""
    if posting.get("source") != "pinpoint":
        return None
    urls = [
        value for field in ("application_url", "posting_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    coordinates = [exact_pinpoint_coordinates(url, allow_application=True) for url in urls]
    if not coordinates or coordinates[0] is None or any(c != coordinates[0] for c in coordinates):
        return None
    board, token = coordinates[0]
    # Pinpoint numeric requisition IDs are not interchangeable with variant UUIDs.
    if posting.get("source_posting_id") != token:
        return None
    return pinpoint_url(board, token)


def _teamtailor_private_url(posting):
    """Bind the source-declared numeric ID and canonical hosted URL, not slug alone."""
    if posting.get("source") != "teamtailor":
        return None
    urls = [
        value for field in ("application_url", "posting_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    canonical = [teamtailor_canonical_url(url) for url in urls]
    if not canonical or canonical[0] is None or any(url != canonical[0] for url in canonical):
        return None
    identity = exact_teamtailor_coordinates(canonical[0])
    if identity is None or posting.get("source_posting_id") != identity[1]:
        return None
    return canonical[0]


def _recruitee_private_url(posting):
    if posting.get("source") != "recruitee" or numeric_id(posting.get("source_posting_id")) is None:
        return None
    urls = [value for field in ("application_url", "posting_url")
            if (value := unwrap_field(posting.get(field))) is not None]
    canonical = [recruitee_canonical_url(url) for url in urls]
    if not canonical or canonical[0] is None or any(url != canonical[0] for url in canonical):
        return None
    return canonical[0]


def _breezy_private_url(posting):
    """Do not accept a different friendly slug or a contradictory stable code."""
    if posting.get("source") != "breezy":
        return None
    urls = [
        value for field in ("application_url", "posting_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    canonical = [breezy_canonical_url(url) for url in urls]
    if not canonical or canonical[0] is None or any(url != canonical[0] for url in canonical):
        return None
    identity = exact_breezy_coordinates(canonical[0])
    if identity is None or posting.get("source_posting_id") != identity[1]:
        return None
    return canonical[0]


def _personio_private_url(posting):
    if posting.get("source") != "personio":
        return None
    urls = [
        value for field in ("posting_url", "application_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    coordinates = [exact_personio_coordinates(url, allow_application=True) for url in urls]
    if not coordinates or coordinates[0] is None or any(c != coordinates[0] for c in coordinates):
        return None
    if posting.get("source_posting_id") != coordinates[0][1]:
        return None
    return personio_page_url(urls[0])


def _workable_private_url(posting):
    """Index source ID and all supplied URLs must bind to one exact shortcode."""
    if posting.get("source") != "workable":
        return None
    urls = [
        value for field in ("application_url", "posting_url")
        if (value := unwrap_field(posting.get(field))) is not None
    ]
    # Workable documents boardless public shortlinks alongside its account
    # URLs. They can corroborate an exact board-qualified sibling URL when
    # the shortcode matches; they cannot establish a board by themselves.
    qualified = {canonical for url in urls if (canonical := workable_canonical_url(url)) is not None}
    if len(qualified) != 1:
        return None
    canonical = qualified.pop()
    identity = exact_workable_coordinates(canonical)
    if identity is None or posting.get("source_posting_id") != identity[1]:
        return None
    if any(workable_canonical_url(url) != canonical and exact_workable_shortlink_code(url) != identity[1]
           for url in urls):
        return None
    return canonical


def extract_headcountlabs_lead(
    record: dict[str, Any],
    *,
    region: str,
    allowed_countries: set[str],
    brief: SearchBrief | None = None,
    candidate_extractor: Callable[[str], dict[str, Any] | None] | None = None,
) -> HeadcountLabsLead:
    """Validate and extract exact job-level ATS lead coordinates from one Headcount Labs job.

    Headcount Labs timestamps are intentionally ignored as proof of publication age;
    only the official employer ATS endpoint may establish the 72-hour window.
    """
    extractor = candidate_extractor or _default_candidate_extractor
    job_id = str(record.get("job_id") or "").strip()
    employer_name = str(unwrap_field(record.get("employer_name")) or "").strip()
    title = str(unwrap_field(record.get("title")) or "").strip()
    postings = record.get("postings") if isinstance(record.get("postings"), list) else []
    first_posting = postings[0] if postings and isinstance(postings[0], dict) else None
    first_source = str(first_posting.get("source") or "unknown") if first_posting else "unknown"

    def reject(reason: str, url: str | None = None) -> HeadcountLabsLead:
        private_url = None
        if first_posting and first_source == "ashby":
            for name in ("application_url", "posting_url"):
                value = unwrap_field(first_posting.get(name))
                if isinstance(value, str) and 1 <= len(value) <= 2048:
                    private_url = value.strip()
                    break
        if first_posting and first_source in {"gem", "pinpoint", "teamtailor", "breezy", "workable", "recruitee", "personio"} and sum(
            isinstance(p, dict) and p.get("source") == first_source for p in postings
        ) == 1:
            resolver = {
                "gem": _gem_private_url, "pinpoint": _pinpoint_private_url,
                "teamtailor": _teamtailor_private_url,
                "breezy": _breezy_private_url,
                "personio": _personio_private_url,
                "workable": _workable_private_url,
                "recruitee": _recruitee_private_url,
            }[first_source]
            private_url = resolver(first_posting)
        return HeadcountLabsLead(
            job_id=job_id,
            region=region,
            employer_name=employer_name,
            title=title,
            source_platform=first_source,
            discovered_url=url,
            ats_candidate=None,
            rejection_reason=reason,
            private_review_url=private_url,
            source_posting_evidence=_posting_evidence(record, first_posting, url=url, url_field=None),
        )

    currentness = record.get("currentness")
    if isinstance(currentness, str) and currentness != "current":
        return reject("not_current")
    if record.get("stale") is True:
        return reject("stale_index_record")

    arrangement = unwrap_field(record.get("work_arrangement"))
    if arrangement != "remote":
        return reject("wrong_work_mode")

    countries = _record_countries(record)
    if allowed_countries and not (countries & allowed_countries):
        return reject("wrong_region")

    if not _record_matches_title(title, brief):
        return reject("role_miss")

    if not postings:
        return reject("missing_url")

    saw_listed = False
    saw_closed_check = False
    saw_url: str | None = None
    for posting in postings:
        if not isinstance(posting, dict):
            continue
        status = posting.get("posting_status")
        if isinstance(status, str) and status != "listed":
            continue
        saw_listed = True
        check = posting.get("latest_application_check")
        if isinstance(check, dict) and check.get("result") in _UNAVAILABLE_CHECK_RESULTS:
            saw_closed_check = True
            continue
        source_platform = str(posting.get("source") or "unknown")
        raw_posting_id = posting.get("source_posting_id")
        source_posting_id = raw_posting_id.strip() if isinstance(raw_posting_id, str) and raw_posting_id.strip() else None
        for url_field in ("application_url", "posting_url"):
            raw_url = unwrap_field(posting.get(url_field))
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            url = raw_url.strip()
            if saw_url is None:
                saw_url = url
            # Explicit private-only provider: never allow a future general
            # extractor to route this source into the board-admission queue.
            if source_platform in {"gem", "pinpoint", "teamtailor", "breezy", "recruitee", "personio"}:
                continue
            candidate = extractor(url) or _workable_candidate(url)
            if candidate is not None:
                provider_posting_id, external_path = extract_posting_coordinates(
                    url,
                    candidate,
                    source_posting_id=source_posting_id,
                )
                # An index application URL may identify the Greenhouse board
                # without a numeric posting ID. Prefer a precise sibling URL
                # of the *same index posting* only when its board identity
                # matches; never guess a posting ID or change provider/board.
                if (
                    url_field == "application_url"
                    and source_platform == candidate.get("source") == "greenhouse"
                    and provider_posting_id is None
                ):
                    sibling = unwrap_field(posting.get("posting_url"))
                    if isinstance(sibling, str) and sibling.strip():
                        sibling = sibling.strip()
                        try:
                            sibling_candidate = extractor(sibling)
                            sibling_id = (
                                extract_posting_coordinates(sibling, sibling_candidate)[0]
                                if sibling_candidate is not None else None
                            )
                        except ValueError:
                            sibling_candidate, sibling_id = None, None
                        if (
                            sibling_candidate is not None
                            and sibling_candidate.get("source") == "greenhouse"
                            and sibling_candidate.get("target_identity") == candidate.get("target_identity")
                            and sibling_candidate.get("coordinates") == candidate.get("coordinates")
                            and sibling_id is not None
                        ):
                            continue
                return HeadcountLabsLead(
                    job_id=job_id,
                    region=region,
                    employer_name=employer_name,
                    title=title,
                    source_platform=source_platform,
                    discovered_url=url,
                    ats_candidate=candidate,
                    rejection_reason=None,
                    provider_posting_id=provider_posting_id,
                    external_path=external_path,
                    source_url_field=url_field,
                    private_review_url=(
                        _workable_private_url(posting)
                        if source_platform == "workable" and candidate.get("source") == "workable"
                        and sum(isinstance(p, dict) and p.get("source") == "workable" for p in postings) == 1
                        else None
                    ),
                    source_posting_evidence=_posting_evidence(
                        record,
                        posting,
                        url=url,
                        url_field=url_field,
                    ),
                )

    if not saw_listed:
        return reject("posting_not_listed")
    if saw_closed_check and saw_url is None:
        return reject("closed_application")
    if saw_url is None:
        return reject("missing_url")
    # Preserve at most one exact private posting, without normal board admission.
    # Existing Gem precedence is unchanged when a record has both providers.
    for provider, resolver, exact in (
        ("gem", _gem_private_url, exact_gem_coordinates),
        ("pinpoint", _pinpoint_private_url, exact_pinpoint_coordinates),
        ("teamtailor", _teamtailor_private_url, exact_teamtailor_coordinates),
        ("breezy", _breezy_private_url, exact_breezy_coordinates),
        ("recruitee", _recruitee_private_url, exact_recruitee_coordinates),
        ("personio", _personio_private_url, exact_personio_coordinates),
    ):
        candidates = [p for p in postings if isinstance(p, dict) and p.get("source") == provider]
        if len(candidates) != 1:
            continue
        posting = candidates[0]
        if posting.get("posting_status") != "listed":
            continue
        check = posting.get("latest_application_check")
        outcome = check.get("result") if isinstance(check, dict) else None
        private_url = resolver(posting)
        coordinates = exact(private_url)
        if coordinates is not None and outcome in (None, "available", "unknown", "unchecked"):
            return HeadcountLabsLead(
                job_id=job_id, region=region, employer_name=employer_name, title=title,
                source_platform=provider, discovered_url=saw_url, ats_candidate=None,
                rejection_reason="unsupported_source", private_review_url=private_url,
                provider_posting_id=(numeric_id(posting.get("source_posting_id")) if provider == "recruitee" else coordinates[1]),
                source_posting_evidence=_posting_evidence(
                    record, posting, url=private_url, url_field=None,
                ),
            )
    return reject("unsupported_source", url=saw_url)


def load_us_brief(path: Path = DEFAULT_US_BRIEF_PATH) -> SearchBrief | None:
    if not path.exists():
        return None
    return load_search_brief(path)



_ADMITTED_SIBLING_SELECTION = "admitted_sibling_v1"


def _prefer_admitted_sibling(record, legacy, *, region, allowed_countries, brief,
                            candidate_extractor, admitted):
    """Prefer one unambiguous exact core sibling, never invent admission.

    The ordinary selector remains the default for old cursor scopes. Optional
    private-provider leads and record-level failures are never replaced.
    """
    from job_scout.exact_core_posting import CORE_DETAIL_PROVIDERS

    if (legacy.rejection_reason is not None or not legacy.ats_candidate
            or legacy.source_platform not in CORE_DETAIL_PROVIDERS
            or legacy.ats_candidate.get("source") != legacy.source_platform
            or not admitted):
        return legacy

    def exact(url, source=None):
        if not isinstance(url, str) or not url.strip() or len(url) > 2048:
            return None
        url = url.strip()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
            return None
        candidate = candidate_extractor(url)
        if not candidate or candidate.get("source") not in CORE_DETAIL_PROVIDERS:
            return None
        actual_source = candidate["source"]
        if source is not None and actual_source != source:
            return None
        source = actual_source
        posting, external = extract_posting_coordinates(url, candidate)
        requested = external if source == "workday" else posting
        if not requested or (source == "greenhouse" and (not posting.isdigit() or int(posting) < 1)):
            return None
        return (source, candidate["target_identity"], requested,
                _digest_json(candidate["coordinates"])), posting, external

    try:
        first = exact(legacy.discovered_url, legacy.source_platform)
        if first is not None and first[0][1] in admitted:
            return legacy
        postings = record.get("postings")
        if not isinstance(postings, list) or not 2 <= len(postings) <= 64:
            return legacy
        observations = {}
        source_ids = {}
        possible = []
        for posting in postings:
            if isinstance(posting, dict):
                declared = posting.get("source_posting_id")
                platform = posting.get("source")
                if isinstance(declared, str) and declared.strip() and isinstance(platform, str):
                    key = (platform, declared.strip())
                    source_ids[key] = source_ids.get(key, 0) + 1
        for posting in postings:
            if not isinstance(posting, dict):
                continue
            source = str(posting.get("source") or "unknown")
            matches = {}
            for url_field in ("application_url", "posting_url"):
                coordinate = exact(unwrap_field(posting.get(url_field)))
                if coordinate is not None:
                    key, post_id, external = coordinate
                    matches[key] = (post_id, external)
            for key in matches:
                observations[key] = observations.get(key, 0) + 1
            if len(matches) != 1:
                continue
            key, (post_id, external) = next(iter(matches.items()))
            if key[0] != source or key[1] not in admitted:
                continue
            if posting.get("posting_status") != "listed":
                continue
            check = posting.get("latest_application_check")
            if check is not None and (not isinstance(check, dict)
                                      or check.get("result") not in {"available", "unknown", "unchecked"}):
                continue
            explicit_id = posting.get("source_posting_id")
            if explicit_id is not None and (
                not isinstance(explicit_id, str) or not explicit_id.strip()
                or (post_id is not None and explicit_id.strip() != post_id)
            ):
                continue
            # A contradictory same-source raw ID without a parseable URL
            # must not be discarded while promoting the other observation.
            raw_key = (source, explicit_id.strip() if isinstance(explicit_id, str) else post_id)
            allowed_mentions = int(isinstance(explicit_id, str))
            if raw_key[1] is not None and source_ids.get(raw_key, 0) > allowed_mentions:
                continue
            # Use the same extraction and record eligibility gates; only
            # examine this actual posting, never combine fields across links.
            lead = extract_headcountlabs_lead(
                {**record, "postings": [posting]}, region=region, allowed_countries=allowed_countries,
                brief=brief, candidate_extractor=candidate_extractor,
            )
            if (lead.rejection_reason or not lead.ats_candidate
                    or lead.source_platform != source
                    or lead.provider_posting_id != post_id
                    or lead.external_path != external):
                continue
            chosen = exact(lead.discovered_url, source)
            if chosen is not None and chosen[0] == key:
                possible.append((key, lead))
        if len(possible) == 1 and observations[possible[0][0]] == 1:
            return possible[0][1]
    except (KeyError, TypeError, ValueError):
        return legacy
    return legacy


class HeadcountLabsDiscovery:
    """Bounded, quota-guarded, incremental discovery against Headcount Labs REST API."""

    def __init__(
        self,
        client: httpx.Client,
        store: SourceDiscoveryStore,
        *,
        api_key: str | None = None,
        enabled: bool | None = None,
        monthly_record_cap: int = MONTHLY_RECORD_CAP,
        free_allowance: int = FREE_TIER_RECORD_ALLOWANCE,
        max_records_per_run: int = 500,
        max_requests_per_run: int = 40,
        delay_seconds: float = MIN_REQUEST_INTERVAL_SECONDS,
        us_brief: SearchBrief | None = None,
        eu_brief: SearchBrief | None = None,
        allow_unconfigured_europe: bool = True,
        candidate_extractor: Callable[[str], dict[str, Any] | None] | None = None,
        lead_handler: Callable[..., dict[str, Any]] | None = None,
        resume_context: str | None = None,
        prefer_admitted_sibling: bool = False,
        ordinary_workable_admission: bool = False,
        only_region: str | None = None,
        publication_cursor_scope: str | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        shared_index_session: Any | None = None,
    ) -> None:
        if monthly_record_cap < 1 or monthly_record_cap > free_allowance:
            raise ValueError("monthly_record_cap must be between 1 and free_allowance")
        if max_records_per_run < 1:
            raise ValueError("max_records_per_run must be positive")
        if max_requests_per_run < 1:
            raise ValueError("max_requests_per_run must be positive")
        self.client = client
        self.store = store
        self._api_key = resolve_api_key(api_key)
        self.enabled = is_enabled(enabled)
        self.monthly_record_cap = monthly_record_cap
        self.free_allowance = free_allowance
        self.max_records_per_run = max_records_per_run
        self.max_requests_per_run = max_requests_per_run
        self.delay_seconds = max(delay_seconds, 0.0)
        self.us_brief = us_brief if us_brief is not None else load_us_brief()
        self.eu_brief = eu_brief
        self.eu_countries = (
            _countries_from_brief(eu_brief, EUROPE_REGION_COUNTRIES)
            if allow_unconfigured_europe else explicit_europe_countries(eu_brief)
        )
        self.candidate_extractor = candidate_extractor or _default_candidate_extractor
        self.lead_handler = lead_handler
        self.resume_context = resume_context
        if type(prefer_admitted_sibling) is not bool:
            raise ValueError("invalid posting selection policy")
        self.prefer_admitted_sibling = prefer_admitted_sibling and bool(lead_handler and resume_context)
        if type(ordinary_workable_admission) is not bool or (ordinary_workable_admission and only_region is not None):
            raise ValueError("Workable board admission is only for ordinary discovery")
        self.ordinary_workable_admission = ordinary_workable_admission
        if (only_region not in (None, "us", "eu")
                or (only_region is None) != (publication_cursor_scope is None)
                or publication_cursor_scope is not None and not re.fullmatch(r"[0-9a-f]{64}", publication_cursor_scope)):
            raise ValueError("invalid scoped publication region or cursor")
        self.only_region = only_region
        self.publication_cursor_scope = publication_cursor_scope
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep_fn
        self._requests_sent = 0
        self._records_consumed = 0
        self._last_request_monotonic: float | None = None
        self._daily_requests_exhausted = False
        self._shared_index_session = shared_index_session
        self._shared_index_required = shared_index_guard_requested() or shared_index_session is not None
        if shared_index_session is not None:
            from job_scout.shared_index_session import SharedIndexSession

            if not isinstance(shared_index_session, SharedIndexSession) or not shared_index_session.validates(
                self._api_key, store, max_records_per_run, max_requests_per_run, client,
            ):
                raise ValueError("shared index authority missing or mismatched")

    def _headers(self) -> dict[str, str]:
        assert self._api_key is not None
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": HEADCOUNTLABS_USER_AGENT,
        }

    # --- Cursor-backed state (reuses existing source_discovery_cursors table) ---

    def _get_json_cursor(self, query_id: str) -> dict[str, Any] | None:
        row = self.store.get_cursor(
            discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
            query_id=query_id,
        )
        if row is None:
            return None
        try:
            payload = json.loads(row["crawl_id"])
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _set_json_cursor(
        self,
        query_id: str,
        payload: dict[str, Any],
        *,
        page: int = 0,
        pages: int = 1,
        updated_at: datetime,
    ) -> None:
        safe_page = max(int(page), 0)
        safe_pages = max(int(pages), safe_page + 1, 1)
        self.store.set_cursor(
            discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
            query_id=query_id,
            crawl_id=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            page=safe_page,
            pages=safe_pages,
            updated_at=updated_at,
        )

    def _get_cooldown_until(self, now: datetime) -> dict[str, Any] | None:
        data = self._get_json_cursor(COOLDOWN_CURSOR_ID)
        if not data:
            return None
        raw_until = data.get("until")
        if not isinstance(raw_until, str):
            return None
        try:
            until = datetime.fromisoformat(raw_until)
        except ValueError:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if now.astimezone(UTC) < until.astimezone(UTC):
            return data
        return None

    def _set_cooldown(
        self,
        *,
        now: datetime,
        retry_after_seconds: int,
        code: str,
        limit_scope: str | None,
    ) -> dict[str, Any]:
        until = now.astimezone(UTC) + timedelta(seconds=retry_after_seconds)
        state = {
            "until": until.isoformat(),
            "code": code,
            "limit_scope": limit_scope,
            "retry_after_seconds": retry_after_seconds,
        }
        self._set_json_cursor(COOLDOWN_CURSOR_ID, state, updated_at=now)
        return state

    def _get_persisted_month_usage(self, now: datetime) -> int:
        month_key = _utc_month_key(now)
        row = self.store.get_cursor(
            discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
            query_id=BUDGET_CURSOR_ID,
        )
        if row is None or row["crawl_id"] != month_key:
            return 0
        return max(int(row["page"]), 0)

    def _persist_month_usage(self, now: datetime, used: int) -> None:
        month_key = _utc_month_key(now)
        safe_used = max(int(used), 0)
        safe_pages = max(self.monthly_record_cap + 1, safe_used + 1)
        self.store.set_cursor(
            discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
            query_id=BUDGET_CURSOR_ID,
            crawl_id=month_key,
            page=safe_used,
            pages=safe_pages,
            updated_at=now,
        )

    # --- HTTP & quota/rate-limit enforcement ---

    def _throttle(self) -> None:
        if self.delay_seconds <= 0:
            return
        now_mono = time.monotonic()
        if self._last_request_monotonic is not None:
            elapsed = now_mono - self._last_request_monotonic
            remaining = self.delay_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _request_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None,
        now: datetime,
        expect_records: bool,
        known_used: int,
        reclaim_same_day: bool = False,
    ) -> tuple[dict[str, Any], int]:
        """Send one authenticated GET request and enforce quota/rate limits."""
        if self._daily_requests_exhausted:
            raise HeadcountLabsStopError(
                "daily_request_cap", "Headcount Labs reports no daily requests remaining",
            )
        if self._requests_sent >= self.max_requests_per_run:
            raise HeadcountLabsStopError(
                "run_request_cap",
                "Headcount Labs per-run request cap reached",
            )
        if self._shared_index_required and self._shared_index_session is None:
            raise HeadcountLabsStopError("shared_quota_held", "Shared quota trusted run authority unavailable")
        self._throttle()
        if reclaim_same_day:
            latest = self._clock()
            if latest.utcoffset() is None or latest.astimezone(UTC).date() != now.date():
                # Optional continuation must not acquire a reservation or
                # consume an HTTP request in a different UTC allowance window.
                raise HeadcountLabsStopError(
                    "reclaim_day_changed", "Optional reclaim UTC allowance window changed",
                )
        permit = None
        if self._shared_index_session is not None:
            permit = self._shared_index_session.reserve(path, params)
            if permit is None:
                raise HeadcountLabsStopError("shared_quota_held", "Shared quota reservation unavailable")
        try:
            return self._send_reserved_request_json(path, params=params, now=now,
                expect_records=expect_records, known_used=known_used, permit=permit)
        finally:
            if permit is not None:
                # Any transport, HTTP, parsing or other early exit consumes the
                # guarded reply opportunity while leaving unknown debit pending.
                self._shared_index_session.hold_unknown(permit)

    def _send_reserved_request_json(
        self, path: str, *, params: dict[str, Any] | None, now: datetime,
        expect_records: bool, known_used: int, permit,
    ) -> tuple[dict[str, Any], int]:
        self._requests_sent += 1
        url = f"{HEADCOUNTLABS_API_BASE}{path}"
        try:
            from job_scout.headcount_hourly_session import JournalBoundHeadcountListSession

            if permit is not None and type(self._shared_index_session) is JournalBoundHeadcountListSession:
                response = self._shared_index_session.send_observation(
                    client=self.client, url=url, params=params, headers=self._headers(), permit=permit,
                )
            else:
                response = self.client.get(
                    url, params=params, headers=self._headers(),
                    **({"follow_redirects": False} if permit is not None else {}),
                )
        except httpx.RequestError as exc:
            raise HeadcountLabsStopError(
                "network_error",
                f"Headcount Labs transport failure: {type(exc).__name__}",
            ) from exc

        status = response.status_code
        body: Any = None
        try:
            body = response.json()
        except ValueError:
            body = None

        error_obj = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
        error_code = str(error_obj.get("code") or "") or None
        limit_scope = str(error_obj.get("limit_scope") or "") or None

        daily_remaining = _safe_int_header(response.headers, "X-Data-Requests-Remaining")
        if daily_remaining == 0 and status != 429:
            self._daily_requests_exhausted = True
            self._set_cooldown(
                now=now,
                retry_after_seconds=3600,
                code="daily_request_cap",
                limit_scope="day",
            )

        if status == 401:
            raise HeadcountLabsStopError(
                "auth_failed",
                f"Headcount Labs rejected API credentials ({error_code or 'HTTP 401'})",
                http_status=401,
                code=error_code,
            )
        if status == 402:
            raise HeadcountLabsStopError(
                "card_required",
                "Headcount Labs requires payment enrollment; stopping on free-tier-only policy",
                http_status=402,
                code=error_code,
            )
        if status == 403:
            raise HeadcountLabsStopError(
                "insufficient_scope",
                f"Headcount Labs API key lacks scope ({error_code or 'HTTP 403'})",
                http_status=403,
                code=error_code,
            )
        if status == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"), now)
            self._set_cooldown(
                now=now,
                retry_after_seconds=retry_after,
                code=error_code or "rate_limited",
                limit_scope=limit_scope,
            )
            reason = (
                "quota_exhausted"
                if error_code == "data_limit_exceeded"
                or limit_scope in {"free_records", "overage", "spend_cap"}
                else "rate_limited"
            )
            raise HeadcountLabsStopError(
                reason,
                f"Headcount Labs returned HTTP 429 ({error_code or 'rate_limited'}, scope={limit_scope})",
                http_status=429,
                code=error_code,
                limit_scope=limit_scope,
                retry_after_seconds=retry_after,
            )
        if status == 400:
            detail = str(error_obj.get("message") or "")
            if self._api_key:
                detail = detail.replace(self._api_key, "[redacted]")
            detail = re.sub(r"(?i)(?:jc_live_|ar_live_)[A-Za-z0-9_.-]+", "[redacted]", detail)
            detail = re.sub(r"(?i)Bearer\s+[^\s,;]+", "Bearer [redacted]", detail)
            detail = " ".join(detail.split())[:240]
            raise HeadcountLabsStopError(
                "invalid_request",
                f"Headcount Labs rejected request ({error_code or 'HTTP 400'})"
                + (f": {detail}" if detail else ""),
                http_status=400,
                code=error_code,
            )
        if status in {503, 504}:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"), now)
            raise HeadcountLabsStopError(
                "query_too_broad" if error_code == "query_too_broad" else "service_unavailable",
                f"Headcount Labs returned HTTP {status} ({error_code or 'unavailable'})",
                http_status=status,
                code=error_code,
                retry_after_seconds=None if error_code == "query_too_broad" else retry_after,
            )
        if status != 200 or not isinstance(body, dict):
            raise HeadcountLabsStopError(
                "malformed_response",
                f"Headcount Labs returned unexpected HTTP {status}",
                http_status=status,
                code=error_code,
            )

        guarded_charge = None
        if permit is not None:
            settled = self._shared_index_session.settle(permit, response, path)
            guarded_charge = self._shared_index_session.last_confirmed_charge
            if not settled:
                if guarded_charge is not None:
                    self._records_consumed += guarded_charge
                raise HeadcountLabsStopError("shared_quota_held", "Shared quota response proof unavailable")
        updated_used = known_used
        if expect_records:
            charged = _safe_int_header(response.headers, "X-Data-Records-Charged")
            if charged is None:
                items = body.get("data")
                charged = len(items) if isinstance(items, list) else 0
            if guarded_charge is not None:
                charged = max(charged, guarded_charge)
            self._records_consumed += charged
            updated_used = max(updated_used + charged, known_used)

        header_used = _safe_int_header(response.headers, "X-Data-Records-Used")
        if header_used is not None:
            updated_used = max(updated_used, header_used)

        header_remaining = _safe_int_header(response.headers, "X-Data-Records-Remaining")
        if header_remaining is not None:
            explicit_limit = _safe_int_header(response.headers, "X-Data-Records-Limit")
            header_limit = explicit_limit or self.free_allowance
            implied_used = max(header_limit - header_remaining, 0)
            # The official monthly allowance headers report total and remaining.
            # Only a sane same-response pair for this configured free allowance
            # is authoritative even above the reserve. Never lower known usage.
            # https://headcountlabs.com/docs/rate-limits/
            buffer = max(self.free_allowance - self.monthly_record_cap, 0)
            if explicit_limit == self.free_allowance and header_remaining <= explicit_limit:
                updated_used = max(updated_used, implied_used)
            elif header_limit >= self.free_allowance and header_remaining <= buffer:
                updated_used = max(updated_used, self.monthly_record_cap)
            elif header_limit <= self.monthly_record_cap:
                updated_used = max(updated_used, implied_used)

        if permit is not None:
            updated_used = max(updated_used, self._shared_index_session.floor.records)
        self._persist_month_usage(now, updated_used)
        return body, updated_used

    def _preflight_usage(self, now: datetime) -> int:
        """Check free ``GET /v1/usage/analytics`` before requesting any job records."""
        persisted_used = self._get_persisted_month_usage(now)
        if persisted_used >= self.monthly_record_cap:
            raise HeadcountLabsStopError(
                "quota_exhausted",
                f"Persisted Headcount Labs monthly usage ({persisted_used}) reached cap ({self.monthly_record_cap})",
            )
        from_ts, to_ts = _utc_usage_window(now)
        body, header_used = self._request_json(
            "/v1/usage/analytics",
            params={"from": from_ts, "to": to_ts},
            now=now,
            expect_records=False,
            known_used=persisted_used,
        )
        rows = body.get("data")
        if not isinstance(rows, list):
            raise HeadcountLabsStopError(
                "usage_unavailable",
                "Headcount Labs usage analytics response lacks data list",
            )
        server_used = 0
        for row in rows:
            if not isinstance(row, dict):
                raise HeadcountLabsStopError(
                    "usage_unavailable",
                    "Headcount Labs usage analytics row is malformed",
                )
            returned = row.get("returned_records")
            if not isinstance(returned, int) or returned < 0:
                raise HeadcountLabsStopError(
                    "usage_unavailable",
                    "Headcount Labs usage analytics returned_records missing or invalid",
                )
            server_used += returned
        effective_used = max(server_used, persisted_used, header_used)
        self._persist_month_usage(now, effective_used)
        if effective_used >= self.monthly_record_cap:
            raise HeadcountLabsStopError(
                "quota_exhausted",
                f"Headcount Labs monthly usage ({effective_used}) reached cap ({self.monthly_record_cap})",
            )
        return effective_used

    # --- Public discovery & shared extraction ---

    def ingest_records(
        self,
        records: Iterable[dict[str, Any]],
        *,
        region: str,
        allowed_countries: set[str],
        brief: SearchBrief | None,
        base_target_identities: set[str],
        observed_at: datetime,
        query_id: str,
        snapshot_id: str,
        queue_board_fallback: bool = True,
        queue_workable_board_fallback: bool = False,
        prefer_admitted_sibling: bool = False,
    ) -> dict[str, Any]:
        """Extract job-level leads and optionally queue secondary board fallback evidence."""
        failures: Counter[str] = Counter()
        source_counts: Counter[str] = Counter()
        pending_observations: list[dict[str, Any]] = []
        seen_identities: set[str] = set()
        raw_leads = 0
        canonical_ats_leads = 0
        single_posting_verifiable = 0
        deferred_no_single_posting_api = 0
        deferred_missing_posting_id = 0
        already_in_frozen_registry = 0
        duplicates_suppressed = 0
        leads: list[HeadcountLabsLead] = []
        board_store_sources = {"greenhouse", "ashby", "lever", "smartrecruiters", "workday"}

        for record in records:
            raw_leads += 1
            lead = extract_headcountlabs_lead(
                record,
                region=region,
                allowed_countries=allowed_countries,
                brief=brief,
                candidate_extractor=self.candidate_extractor,
            )
            if prefer_admitted_sibling:
                lead = _prefer_admitted_sibling(
                    record, lead, region=region, allowed_countries=allowed_countries,
                    brief=brief, candidate_extractor=self.candidate_extractor,
                    admitted=base_target_identities,
                )
            leads.append(lead)
            if lead.rejection_reason is not None or lead.ats_candidate is None:
                failures[lead.rejection_reason or "unknown"] += 1
                continue
            canonical_ats_leads += 1
            candidate = lead.ats_candidate
            source = str(candidate["source"])
            identity = candidate["target_identity"]
            source_counts[source] += 1

            # Endpoint capability only: Workable exact details cannot prove
            # original publication or application acceptance.
            if (
                source in {"greenhouse", "smartrecruiters", "workable", "lever"} and lead.provider_posting_id
            ) or (source == "workday" and lead.external_path):
                single_posting_verifiable += 1
            elif source == "ashby":
                deferred_no_single_posting_api += 1
            else:
                deferred_missing_posting_id += 1

            # Workable inventory is limited to the existing approved board
            # scope, never inferred from an unqualified or contradictory hint.
            queue_workable = False
            if source == "workable" and queue_board_fallback and queue_workable_board_fallback:
                from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
                from job_scout.workable_canary_runner import _COMPANIES

                exact = exact_workable_coordinates(lead.private_review_url)
                evidence = lead.source_posting_evidence
                check = evidence.get("latest_application_check")
                outcome = check.get("result") if isinstance(check, dict) else None
                if (
                    exact is not None
                    and exact[0] in WORKABLE_ALLOWED_BOARDS
                    and candidate["coordinates"] == {"board": exact[0]}
                    and identity == f"workable:{exact[0]}"
                    and lead.provider_posting_id == exact[1]
                    and evidence.get("source_platform") == "workable"
                    and evidence.get("source_posting_id") == exact[1]
                    and evidence.get("posting_status") == "listed"
                    and evidence.get("observed_work_arrangement") == "remote"
                    and evidence.get("observed_stale") is not True
                    and outcome in (None, "available", "unknown", "unchecked")
                    and evidence.get("known_index_contradiction") is not True
                ):
                    queue_workable = True
                    candidate = {**candidate, "company_hint": _COMPANIES[exact[0]]}
            if source == "workable" and queue_board_fallback and queue_workable_board_fallback and not queue_workable:
                # An incomplete sibling must not prevent a later qualified
                # observation of the same approved board.
                continue
            if identity in seen_identities:
                duplicates_suppressed += 1
                continue
            seen_identities.add(identity)
            if identity in base_target_identities:
                already_in_frozen_registry += 1
                continue
            if queue_board_fallback and (source in board_store_sources or queue_workable):
                pending_observations.append(
                    {
                        **candidate,
                        "discovery_source": HEADCOUNTLABS_DISCOVERY_SOURCE,
                        "crawl_id": snapshot_id,
                        "query_id": query_id,
                        # Store observation date, NEVER claim Headcount Labs date as employer publication.
                        "captured_at": observed_at.astimezone(UTC).strftime("%Y%m%d%H%M%S"),
                        "discovered_url": lead.discovered_url or "",
                        "observed_at": observed_at,
                    }
                )

        new_targets, evidence_rows = (
            self.store.observe_candidates(pending_observations) if pending_observations else (0, 0)
        )
        return {
            "raw_leads": raw_leads,
            "canonical_ats_leads": canonical_ats_leads,
            "single_posting_verifiable": single_posting_verifiable,
            "deferred_no_single_posting_api": deferred_no_single_posting_api,
            "deferred_missing_posting_id": deferred_missing_posting_id,
            "verified_jobs": 0,
            "board_queue_mode": "secondary_board_fallback" if queue_board_fallback else "disabled",
            "unique_targets_seen": len(seen_identities),
            "already_in_frozen_registry": already_in_frozen_registry,
            "duplicates_suppressed": duplicates_suppressed,
            "new_targets": new_targets,
            "evidence_rows_inserted": evidence_rows,
            "supported_urls_by_source": dict(sorted(source_counts.items())),
            "failures_by_reason": dict(sorted(failures.items())),
            "_leads": leads,
        }

    def _discover_region(
        self,
        *,
        region: str,
        countries: tuple[str, ...],
        brief: SearchBrief | None,
        base_target_identities: set[str],
        now: datetime,
        month_used: int,
        remaining_run_records: int,
        fair_share: int | None = None,
        new_page_limit: int = MAX_JOBS_PAGE_LIMIT,
        expected_reclaim_state: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int, int]:
        """Page a role-filtered search instead of consuming the global changes feed.

        Headcount list cursors bind filters, sort, limit and snapshot. Preserve those
        arguments across runs; only move the watermark after every chunk completes.
        Older unfiltered changes cursors are deliberately reseeded once.
        """
        query_id = f"region:{region}"
        chunks = list(_chunk_countries(countries))
        state = self._get_json_cursor(query_id) or {}
        if expected_reclaim_state is not None and _digest_json(state) != _digest_json(expected_reclaim_state):
            # Another operation or unexpected storage response changed the
            # exact continuation. Never start/recount/replay a different page
            # as part of optional unused-capacity recovery.
            return {"_reclaim_not_attempted": True}, month_used, remaining_run_records
        started = now
        previous = None
        chunk_index = 0
        cursor = None
        page_limit = None
        page_progress = None
        projection = LEAD_LIST_PROJECTION
        expected_scope = {"countries": list(countries), "title": build_title_advanced(brief)}
        if self.publication_cursor_scope is not None:
            # A newly authorized profile must not inherit a completed
            # watermark from a search that could not prepare its vacancies.
            expected_scope["publication_scope"] = self.publication_cursor_scope
        # The provider's has_application_url filter excludes postings for
        # which the index has only the exact official listing URL. Existing
        # extraction and employer verification can independently prove either
        # URL. Keep a legacy unfinished search's exact query and page hash;
        # only a terminal old scope can transition to a new capped recent
        # search (without inheriting its incomplete coverage watermark).
        legacy_scope = expected_scope
        expected_scope = {**legacy_scope, "url_filter": "exact_url_local_v1"}
        old_exact_scope = expected_scope
        terminal = (
            state.get("complete") is True
            and type(state.get("chunk")) is int and state["chunk"] == len(chunks)
            and state.get("cursor") is None and state.get("page_limit") is None
            and state.get("page_progress") is None
        )
        stored_scope = state.get("scope")
        new_scope = {**old_exact_scope, "posting_selection": _ADMITTED_SIBLING_SELECTION}
        # The selection version is local, not a changed provider query.
        # Legacy unfinished pages retain their original extraction algorithm.
        if self.prefer_admitted_sibling:
            if state.get("mode") == "filtered-list-v1" and stored_scope in (legacy_scope, old_exact_scope) and not terminal:
                expected_scope = stored_scope
            else:
                expected_scope = new_scope
        legacy_application_url = (
            state.get("mode") == "filtered-list-v1"
            and stored_scope == legacy_scope and not terminal
        )
        if legacy_application_url:
            expected_scope = legacy_scope

        def held_selection():
            return {
                **{key: 0 for key in ("raw_leads", "canonical_ats_leads", "new_targets",
                   "evidence_rows_inserted", "duplicates_suppressed", "already_in_frozen_registry")},
                "region": region, "mode": "filtered_list", "records_consumed": 0,
                "stopped_reason": "posting_selection_pending", "retry_required": 1,
                "failures_by_reason": {}, "supported_urls_by_source": {},
            }, month_used, remaining_run_records

        if (isinstance(stored_scope, dict) and "posting_selection" in stored_scope
                and (stored_scope["posting_selection"] != _ADMITTED_SIBLING_SELECTION
                     or not self.prefer_admitted_sibling) and not terminal):
            return held_selection()
        same_scope = stored_scope == expected_scope
        # A completed old exact-URL scope can retain its last watermark.
        # The original legacy URL-filtered terminal behavior stays unchanged.
        if self.prefer_admitted_sibling and terminal and stored_scope == old_exact_scope:
            same_scope = True
        if state.get("mode") == "filtered-list-v1" and same_scope:
            try:
                if state.get("complete"):
                    previous = datetime.fromisoformat(state["started_at"]).astimezone(UTC)
                else:
                    started = datetime.fromisoformat(state["started_at"]).astimezone(UTC)
                    raw_previous = state.get("previous_started_at")
                    previous = datetime.fromisoformat(raw_previous).astimezone(UTC) if raw_previous else None
                    chunk_index = int(state["chunk"])
                    cursor = state.get("cursor")
                    page_limit = state.get("page_limit")
                    # Legacy unfinished searches used the full response. Never
                    # change representation while an existing cursor/page hash
                    # is pinned. New searches use the documented minimal fields.
                    projection = state.get("projection")
                    if projection not in (None, LEAD_LIST_PROJECTION):
                        raise ValueError("unknown list projection")
                    saved = state.get("page_progress")
                    if isinstance(saved, dict) and self.resume_context and self.lead_handler:
                        from job_scout.review_evidence import _stable_brief_fingerprint
                        expected_context = [self.resume_context, _stable_brief_fingerprint(brief) if brief else None]
                        pending = saved.get("pending")
                        if (
                            saved.get("context") == expected_context
                            and isinstance(saved.get("page_hash"), str)
                            and re.fullmatch(r"[0-9a-f]{64}", saved["page_hash"])
                            and isinstance(pending, list) and 0 < len(pending) <= MAX_JOBS_PAGE_LIMIT
                            and all(isinstance(k, str) and re.fullmatch(r"[0-9a-f]{64}", k) for k in pending)
                            and type(page_limit) is int and 1 <= page_limit <= MAX_JOBS_PAGE_LIMIT
                            # Ordinary discovery runs every 8h; paired regional
                            # slots return after 16h. Keep one next-slot marker
                            # plus the existing 2h scheduling allowance (10/18h).
                            # It only filters an unchanged authorized page;
                            # never freshness evidence or request authority.
                            and timedelta(0) <= now - datetime.fromisoformat(saved["saved_at"])
                            <= timedelta(hours=18 if self.only_region is not None else 10)
                        ):
                            page_progress = saved
                    if saved is not None and page_progress is None:
                        # Changed authorization or expired progress: restart the
                        # same chunk under its original search window.
                        cursor, page_limit = None, None
                    if not 0 <= chunk_index < len(chunks):
                        raise ValueError("invalid chunk")
                    if cursor and (not isinstance(cursor, str) or not isinstance(page_limit, int)
                                   or not 1 <= page_limit <= MAX_JOBS_PAGE_LIMIT):
                        raise ValueError("invalid page cursor")
            except (ValueError, TypeError, KeyError):
                started, previous, chunk_index, cursor, page_limit, page_progress = now, None, 0, None, None, None
                projection = LEAD_LIST_PROJECTION
        # A very old search is no longer useful within the delivery freshness
        # window. Reseed recent listings rather than resurrecting an expired cursor.
        if started > now or now - started > timedelta(hours=72) or (
            previous is not None and (previous > started or now - previous > timedelta(hours=72))
        ):
            started, previous, chunk_index, cursor, page_limit, page_progress = now, None, 0, None, None, None
            projection = LEAD_LIST_PROJECTION

        # A discovery-only invocation cannot consume a pending verification
        # page. Keep its cursor/markers intact until the scoped handler is back.
        if state.get("page_progress") and not (self.resume_context and self.lead_handler):
            return {
                **{key: 0 for key in (
                    "raw_leads", "canonical_ats_leads", "new_targets",
                    "evidence_rows_inserted", "duplicates_suppressed", "already_in_frozen_registry",
                )},
                "region": region, "mode": "filtered_list", "records_consumed": 0,
                "stopped_reason": "employer_verification_pending", "retry_required": 1,
                "failures_by_reason": {}, "supported_urls_by_source": {},
            }, month_used, remaining_run_records

        # First region gets a bounded share. A previously pinned cursor page
        # must fit unchanged, including a legacy page larger than that share.
        # Rotate the first region each run so a full-sized legacy cursor (or
        # a one-record run cap) cannot permanently starve its peer.
        reserved_for_peer = 0
        if fair_share is not None:
            required = page_limit if (cursor or page_progress) and page_limit else 0
            allocation = min(remaining_run_records, max(fair_share, required))
            reserved_for_peer = remaining_run_records - allocation
            remaining_run_records = allocation

        totals: Counter[str] = Counter()
        failures: Counter[str] = Counter()
        sources: Counter[str] = Counter()
        consumed = 0
        snapshot_id = f"hcl-{region}-{started.strftime('%Y%m%dT%H%M%S')}"
        stopped = None
        saved_position = None

        def save_position(complete: bool = False) -> None:
            nonlocal saved_position
            position = {
                "mode": "filtered-list-v1",
                "scope": expected_scope,
                "started_at": started.isoformat(),
                "previous_started_at": previous.isoformat() if previous else None,
                "chunk": chunk_index,
                "cursor": cursor,
                "page_limit": page_limit,
                "complete": complete,
                **({"projection": projection} if projection is not None else {}),
                **({"page_progress": page_progress} if page_progress is not None and not complete else {}),
            }
            self._set_json_cursor(query_id, position, updated_at=now)
            saved_position = position

        # This marks progress after each ingested page, never before persistence.
        # A failed page will be replayed under the ordinary quota safeguards.
        while chunk_index < len(chunks):
            budget = min(remaining_run_records, self.monthly_record_cap - month_used, MAX_JOBS_PAGE_LIMIT)
            if budget < 1 or ((cursor or page_progress) and page_limit and page_limit > budget):
                stopped = "quota_or_run_record_cap"
                break
            country_chunk = chunks[chunk_index]
            filters: dict[str, Any] = {
                "country": ",".join(country_chunk),
                "work_arrangement": "remote",
                "currentness": "current",
                "stale": "false",
                **({"has_application_url": "true"} if legacy_application_url else {}),
                "title_advanced": expected_scope["title"],
                "posted_since": (started - timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if previous is not None:
                filters["updated_since"] = (previous - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                # Replaying a pinned page spends its full Headcount Labs
                # record debit again. Only employer requests are reduced:
                # changing the query or limit cannot safely recover the
                # original pending postings from the provider's cursor.
                if not cursor and not page_progress:
                    count, month_used = self._request_json(
                        "/v1/jobs/count", params=filters, now=now, expect_records=False, known_used=month_used
                    )
                    count_value = count.get("count")
                    if type(count_value) is not int or count_value < 0:
                        raise HeadcountLabsStopError("malformed_response", "Headcount Labs count response invalid")
                    if not count_value:
                        chunk_index += 1
                        page_limit = None
                        save_position(complete=chunk_index == len(chunks))
                        continue
                    # The count response can carry a newer quota header. Do
                    # not spend records based on the pre-count allowance.
                    budget = min(budget, self.monthly_record_cap - month_used)
                    if budget < 1:
                        stopped = "quota_or_run_record_cap"
                        break
                    page_limit = min(budget, count_value, new_page_limit)
                params = {**filters, "sort": "updated", "limit": page_limit}
                if projection is not None:
                    params["fields"] = projection
                if cursor:
                    params["cursor"] = cursor
                charged_before = self._records_consumed
                body, month_used = self._request_json(
                    "/v1/jobs", params=params, now=now, expect_records=True, known_used=month_used,
                    reclaim_same_day=expected_reclaim_state is not None,
                )
            except HeadcountLabsStopError as exc:
                if expected_reclaim_state is not None and exc.reason == "reclaim_day_changed":
                    return {"_reclaim_not_attempted": True}, month_used, remaining_run_records
                if (cursor or page_progress) and exc.reason == "invalid_request":
                    # Expired cursor: restart this exact chunk, not the next one.
                    cursor, page_limit, page_progress = None, None, None
                    save_position()
                if not consumed:
                    raise
                stopped = exc.reason
                failures[exc.reason] += 1
                break
            page = body.get("data")
            if not isinstance(page, list) or (page_limit is not None and len(page) > page_limit):
                raise HeadcountLabsStopError("malformed_response", "Headcount Labs list page invalid")
            if projection is not None and any(
                not isinstance(record, dict) or not set(LEAD_LIST_FIELDS) <= record.keys()
                or not isinstance(record["currentness"], str)
                or type(record["stale"]) is not bool
                or not isinstance(record["job_id"], str) or not record["job_id"]
                or not isinstance(unwrap_field(record["locations"]), list)
                or not isinstance(record["postings"], list)
                or any(not isinstance(posting, dict) for posting in record["postings"])
                for record in page
            ):
                # The record debit was already accounted for. Do not ingest a
                # partial shape or advance the cursor when fields are missing.
                raise HeadcountLabsStopError("malformed_response", "Headcount Labs projected list page incomplete")
            consumed += len(page)
            spent = max(len(page), self._records_consumed - charged_before)
            # Charged records and raw leads both use the same run capacity.
            # If the provider reports a debit larger than this region's share,
            # it also consumes the peer's reserved allocation.
            if spent > remaining_run_records:
                reserved_for_peer = max(reserved_for_peer - (spent - remaining_run_records), 0)
            remaining_run_records = max(remaining_run_records - spent, 0)
            if isinstance(body.get("snapshot_watermark"), str):
                snapshot_id = body["snapshot_watermark"]
            ingested = self.ingest_records(
                (item for item in page if isinstance(item, dict)),
                region=region, allowed_countries=set(countries), brief=brief,
                base_target_identities=base_target_identities, observed_at=now,
                query_id=query_id, snapshot_id=snapshot_id,
                queue_workable_board_fallback=self.ordinary_workable_admission,
                prefer_admitted_sibling=expected_scope.get("posting_selection") == _ADMITTED_SIBLING_SELECTION,
            )
            leads = ingested.pop("_leads", [])
            if self.lead_handler is not None:
                if self.resume_context:
                    from job_scout.review_evidence import _stable_brief_fingerprint
                    context = [self.resume_context, _stable_brief_fingerprint(brief) if brief else None]
                    # The catalog-wide snapshot watermark can change without
                    # any change to this exact page. Bind all raw records and
                    # multiplicity (plus the pinned request/scope above), not
                    # unrelated catalog refreshes. The response's fresh next
                    # cursor is used only after terminal processing.
                    page_hash = _digest_json(sorted(_digest_json(record) for record in page))
                    known_keys = {_lead_resume_key(lead) for lead in leads}
                    pending_keys = None
                    if (page_progress and page_progress["page_hash"] == page_hash
                            and set(page_progress["pending"]) <= known_keys):
                        pending_keys = frozenset(page_progress["pending"])
                    if page_progress and pending_keys is None and cursor:
                        # The index no longer returned the pinned continuation
                        # page. Restart its chunk; never move past missing leads.
                        cursor, page_limit, page_progress = None, None, None
                        save_position()
                        stopped = "employer_verification_pending"
                        totals["retry_required"] += 1
                        break
                    prior_progress = page_progress if pending_keys is not None else None
                    # Full page still enters the handler for contradiction and
                    # withdrawal checks; only terminal requests are suppressed.
                    result = self.lead_handler(leads, brief, now, pending_keys)
                    pending_result = result.pop("_retry_lead_keys", None)
                    page_progress = None
                    if (result.get("retry_required") and isinstance(pending_result, list)
                            and pending_result and set(pending_result) <= known_keys
                            and len(pending_result) <= MAX_JOBS_PAGE_LIMIT):
                        page_progress = {
                            "context": context, "page_hash": page_hash,
                            "pending": sorted(set(pending_result)),
                            "saved_at": prior_progress["saved_at"] if prior_progress else now.isoformat(),
                        }
                        save_position()
                    elif result.get("retry_required") and prior_progress:
                        save_position()
                    ingested.update(result)
                else:
                    ingested.update(self.lead_handler(leads, brief, now))
            failures.update(ingested.pop("failures_by_reason", {}))
            sources.update(ingested.pop("supported_urls_by_source", {}))
            totals.update({k: v for k, v in ingested.items() if type(v) is int})
            # An employer transport failure holds the page for retry. No lost
            # job because a cursor advanced through an incomplete verification.
            if ingested.get("retry_required"):
                stopped = "employer_verification_pending"
                break
            new_cursor = body.get("next_cursor")
            if body.get("has_more") is True and not isinstance(new_cursor, str):
                raise HeadcountLabsStopError("malformed_response", "Headcount Labs omitted continuation cursor")
            if isinstance(new_cursor, str) and new_cursor:
                if new_cursor == cursor:
                    raise HeadcountLabsStopError("malformed_response", "Headcount Labs repeated continuation cursor")
                cursor = new_cursor
            else:
                chunk_index += 1
                cursor, page_limit = None, None
            save_position(complete=chunk_index == len(chunks))
            if expected_reclaim_state is not None and chunk_index < len(chunks):
                stopped = "quota_or_run_record_cap"
                break

        report: dict[str, Any] = {
            **{key: totals[key] for key in (
                "raw_leads", "canonical_ats_leads", "single_posting_verifiable",
                "deferred_no_single_posting_api", "deferred_missing_posting_id",
                "new_targets", "evidence_rows_inserted", "duplicates_suppressed",
                "already_in_frozen_registry", "verified_jobs", "employer_requests_sent",
                "persisted_jobs", "retry_required", "rejected_freshness",
                "rejected_brief", "duplicate_leads", "deferred_unadmitted",
                "deferred_provider", "held_newer_observation", "deferred_or_closed",
            )},
            "region": region, "mode": "filtered_list",
            "countries_queried": list(countries), "records_consumed": consumed,
            "board_queue_mode": "secondary_board_fallback",
            "failures_by_reason": dict(sorted(failures.items())),
            "supported_urls_by_source": dict(sorted(sources.items())),
        }
        if stopped:
            report["stopped_reason"] = stopped
        if (
            fair_share is not None and stopped == "quota_or_run_record_cap" and consumed > 0
            and cursor and type(page_limit) is int and page_limit > 0 and page_progress is None
            and saved_position is not None and saved_position.get("cursor") == cursor
            and saved_position.get("page_limit") == page_limit and saved_position.get("complete") is False
        ):
            # Internal only: the peer must finish first. Reclaim exactly this
            # committed next continuation if it fits the remaining budget.
            report["_reclaim_state"] = saved_position
        return report, month_used, remaining_run_records + reserved_for_peer

    def discover(
        self,
        *,
        base_target_identities: set[str],
        observed_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Run guarded US and Europe Headcount Labs discovery without breaking other sources."""
        now = (observed_at or self._clock()).astimezone(UTC)
        base_report: dict[str, Any] = {
            "source": HEADCOUNTLABS_DISCOVERY_SOURCE,
            "attribution": HEADCOUNTLABS_ATTRIBUTION,
            "monthly_record_cap": self.monthly_record_cap,
            "free_allowance": self.free_allowance,
            "europe_profile_status": (
                "no_authorized_active_europe_profile"
                if not self.eu_countries else
                "discovery_only_no_production_profile_on_main"
                if self.eu_brief is None
                else "configured_brief_discovery_only"
            ),
            "records_consumed": 0,
            "requests_sent": 0,
            "raw_leads": 0,
            "canonical_ats_leads": 0,
            "single_posting_verifiable": 0,
            "deferred_no_single_posting_api": 0,
            "deferred_missing_posting_id": 0,
            "verified_jobs": 0,
            "employer_requests_sent": 0,
            "persisted_jobs": 0,
            "job_level_routing": self.lead_handler is not None,
            "board_queue_mode": "secondary_board_fallback",
            "new_targets": 0,
            "evidence_rows_inserted": 0,
            "duplicates_suppressed": 0,
            "already_in_frozen_registry": 0,
            "failures_by_reason": {},
            "regions": {},
        }
        if not self.enabled:
            return {**base_report, "status": "disabled"}
        if self._api_key is None:
            return {
                **base_report,
                "status": "skipped",
                "reason": "missing_api_key",
            }

        if self._shared_index_required and self._shared_index_session is None:
            return {**base_report, "status": "stopped", "reason": "shared_quota_held"}

        cooldown = self._get_cooldown_until(now)
        if cooldown is not None:
            return {
                **base_report,
                "status": "cooldown",
                "reason": cooldown.get("code") or "rate_limited",
                "cooldown_until": cooldown.get("until"),
                "limit_scope": cooldown.get("limit_scope"),
            }

        try:
            month_used = self._preflight_usage(now)
        except HeadcountLabsStopError as exc:
            return {
                **base_report,
                "status": "stopped",
                "reason": exc.reason,
                "error": str(exc),
                "http_status": exc.http_status,
                "requests_sent": self._requests_sent,
                **({"records_consumed": self._records_consumed} if self._shared_index_session is not None else {}),
                "retry_after_seconds": exc.retry_after_seconds,
            }

        remaining_run_records = min(
            self.max_records_per_run,
            max(self.monthly_record_cap - month_used, 0),
        )
        totals_failures: Counter[str] = Counter()
        totals_sources: Counter[str] = Counter()
        stop_error: HeadcountLabsStopError | None = None

        region_specs = (
            ("us", _countries_from_brief(self.us_brief, US_REGION_COUNTRIES), self.us_brief),
            ("eu", self.eu_countries, self.eu_brief),
        )
        if self.only_region is not None:
            # One paired-policy slot owns one region. Do not silently advance
            # the other region's index watermark without its exact authority.
            for region, _countries, _brief in region_specs:
                if region != self.only_region:
                    base_report["regions"][region] = {"region": region, "status": "skipped", "reason": "other_scope_slot"}
            region_specs = tuple(spec for spec in region_specs if spec[0] == self.only_region)
        both_configured = bool(self.only_region is None and self.us_brief and self.eu_brief and self.eu_countries)
        share = (remaining_run_records + 1) // 2 if both_configured and remaining_run_records else None
        # New cursors use a page no larger than either region's ordinary
        # share, even when the peer has unused capacity this run.
        page_cap = (
            min(MAX_JOBS_PAGE_LIMIT, max(remaining_run_records // 2, 1))
            if share is not None else MAX_JOBS_PAGE_LIMIT
        )
        if share is not None:
            turn = self._get_json_cursor(REGION_TURN_CURSOR_ID) or {}
            if turn.get("next_region") == "eu":
                region_specs = tuple(reversed(region_specs))
            # Persist only the next first-region choice in the existing cursor
            # table. This does not advance either provider page or watermark.
            self._set_json_cursor(
                REGION_TURN_CURSOR_ID,
                {"next_region": region_specs[1][0]},
                updated_at=now,
            )
        region_specs = list(region_specs)
        first_reclaim_state = None
        for index, (region, countries, brief) in enumerate(region_specs):
            if region == "eu" and not countries:
                base_report["regions"][region] = {
                    "region": region,
                    "status": "skipped",
                    "reason": "no_authorized_active_europe_profile",
                }
                continue
            if remaining_run_records < 1 or month_used >= self.monthly_record_cap:
                base_report["regions"][region] = {
                    "region": region,
                    "status": "skipped",
                    "reason": (
                        "quota_exhausted"
                        if month_used >= self.monthly_record_cap
                        else "run_record_cap"
                    ),
                }
                continue
            try:
                region_report, month_used, remaining_run_records = self._discover_region(
                    region=region,
                    countries=countries,
                    brief=brief,
                    base_target_identities=base_target_identities,
                    now=now,
                    month_used=month_used,
                    remaining_run_records=remaining_run_records,
                    fair_share=share if index == 0 else None,
                    new_page_limit=page_cap,
                    expected_reclaim_state=first_reclaim_state if index == 2 else None,
                )
            except HeadcountLabsStopError as exc:
                stop_error = exc
                prior_report = base_report["regions"].get(region, {})
                base_report["regions"][region] = {
                    **prior_report,
                    "region": region,
                    "status": "partial" if prior_report else "stopped",
                    "reason": exc.reason,
                    "error": str(exc),
                }
                totals_failures[exc.reason] += 1
                break

            if region_report.pop("_reclaim_not_attempted", False):
                continue
            reclaim_state = region_report.pop("_reclaim_state", None)
            if index == 0:
                first_reclaim_state = reclaim_state
            combined_region = region_report.copy()
            if index == 2:
                prior = base_report["regions"][region]
                for key, value in region_report.items():
                    if type(value) is int:
                        combined_region[key] += prior.get(key, 0)
                for key in ("failures_by_reason", "supported_urls_by_source"):
                    combined_region[key] = dict(sorted(
                        (Counter(prior[key]) + Counter(region_report[key])).items()
                    ))
            base_report["regions"][region] = {
                "status": "partial" if region_report.get("stopped_reason") else "success", **combined_region,
            }
            base_report["raw_leads"] += region_report["raw_leads"]
            base_report["canonical_ats_leads"] += region_report["canonical_ats_leads"]
            base_report["single_posting_verifiable"] += region_report.get("single_posting_verifiable", 0)
            base_report["deferred_no_single_posting_api"] += region_report.get("deferred_no_single_posting_api", 0)
            base_report["deferred_missing_posting_id"] += region_report.get("deferred_missing_posting_id", 0)
            base_report["verified_jobs"] += region_report.get("verified_jobs", 0)
            base_report["employer_requests_sent"] += region_report.get("employer_requests_sent", 0)
            base_report["persisted_jobs"] += region_report.get("persisted_jobs", 0)
            for key in ("retry_required", "rejected_freshness", "rejected_brief",
                        "duplicate_leads", "deferred_unadmitted", "deferred_provider",
                        "held_newer_observation", "deferred_or_closed"):
                base_report[key] = base_report.get(key, 0) + region_report.get(key, 0)
            base_report["new_targets"] += region_report["new_targets"]
            base_report["evidence_rows_inserted"] += region_report["evidence_rows_inserted"]
            base_report["duplicates_suppressed"] += region_report["duplicates_suppressed"]
            base_report["already_in_frozen_registry"] += region_report["already_in_frozen_registry"]
            totals_failures.update(region_report["failures_by_reason"])
            totals_sources.update(region_report["supported_urls_by_source"])
            if region_report.get("stopped_reason") not in (
                None, "quota_or_run_record_cap", "employer_verification_pending",
            ):
                # A provider-side stop after one successful page is still a
                # global stop; do not use the peer's share to retry the API.
                base_report["reason"] = region_report["stopped_reason"]
                break
            if (
                both_configured and index == 1 and first_reclaim_state is not None
                and not region_report.get("stopped_reason") and not region_report.get("retry_required")
                and first_reclaim_state["page_limit"] <= min(
                    remaining_run_records, self.monthly_record_cap - month_used,
                )
                and self._requests_sent < self.max_requests_per_run
                and not self._daily_requests_exhausted
            ):
                # At most one extra turn, on the first region's existing
                # continuation. No new count or change to the pinned limit.
                # Do not extend the invocation across a UTC quota boundary.
                latest = self._clock()
                if latest.utcoffset() is not None and latest.astimezone(UTC).date() == now.date():
                    region_specs.append(region_specs[0])

        base_report["records_consumed"] = self._records_consumed
        base_report["requests_sent"] = self._requests_sent
        base_report["monthly_records_used"] = month_used
        base_report["monthly_records_remaining_in_cap"] = max(self.monthly_record_cap - month_used, 0)
        base_report["supported_urls_by_source"] = dict(sorted(totals_sources.items()))
        base_report["failures_by_reason"] = dict(sorted(totals_failures.items()))
        if stop_error is not None:
            base_report["status"] = "partial" if base_report["raw_leads"] > 0 else "stopped"
            base_report["reason"] = stop_error.reason
            base_report["error"] = str(stop_error)
            base_report["http_status"] = stop_error.http_status
            if stop_error.retry_after_seconds is not None:
                base_report["retry_after_seconds"] = stop_error.retry_after_seconds
        else:
            base_report["status"] = (
                "partial" if any(
                    r.get("status") == "partial" or (
                        both_configured and r.get("reason") in ("run_record_cap", "quota_exhausted")
                    )
                    for r in base_report["regions"].values()
                ) else "success"
            )
        return base_report
