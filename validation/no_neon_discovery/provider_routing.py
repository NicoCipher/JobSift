"""Shared 12-provider routing and URL recognition for isolated review sourcing.

Production admission (`job_scout.production_registry`) stays unchanged. Rippling
and BambooHR are explicitly excluded at every boundary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from job_scout.domain.models import LeverTargetConfig, SourceTarget, WorkdayTargetConfig
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS, ProductionTarget
from job_scout.source_discovery import DISCOVERY_QUERIES, DiscoveryQuery, candidate_from_url

AUTOMATIC_PROVIDERS = frozenset({
    "greenhouse", "ashby", "lever", "smartrecruiters", "workable",
    "personio", "teamtailor", "recruitee", "pinpoint", "breezy",
})
MANUAL_REVIEW_PROVIDERS = frozenset({"workday", "gem"})
ALL_PROVIDERS = AUTOMATIC_PROVIDERS | MANUAL_REVIEW_PROVIDERS
EXCLUDED_PROVIDERS = frozenset({"rippling", "bamboohr"})

REVIEW_DISCOVERY_QUERIES = (
    *DISCOVERY_QUERIES,
    DiscoveryQuery("workable", "apply.workable.com/*"),
    DiscoveryQuery("personio-de", "*.jobs.personio.de/*"),
    DiscoveryQuery("personio-com", "*.jobs.personio.com/*"),
    DiscoveryQuery("teamtailor", "*.teamtailor.com/jobs/*"),
    DiscoveryQuery("recruitee", "*.recruitee.com/o/*"),
    DiscoveryQuery("pinpoint", "*.pinpointhq.com/en/postings/*"),
    DiscoveryQuery("breezy", "*.breezy.hr/p/*"),
    DiscoveryQuery("gem", "jobs.gem.com/*"),
)

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BOARD_ROOT_HOSTS = {
    "boards.greenhouse.io": ("greenhouse", None),
    "job-boards.greenhouse.io": ("greenhouse", None),
    "jobs.ashbyhq.com": ("ashby", None),
    "jobs.lever.co": ("lever", "global"),
    "jobs.eu.lever.co": ("lever", "eu"),
}
_WORKDAY_HOST = re.compile(r"^(?P<tenant>[a-z0-9][a-z0-9-]{0,62})\.wd\d+\.myworkdayjobs\.com$")
_LOCALE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$")
_PERSONIO_HOST = re.compile(r"^(?P<board>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.jobs\.personio\.(?P<zone>de|com)$")
_TEAMTAILOR_HOST = re.compile(r"^(?P<board>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.teamtailor\.com$")
_RECRUITEE_HOST = re.compile(r"^(?P<board>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.recruitee\.com$")
_PINPOINT_HOST = re.compile(r"^(?P<board>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.pinpointhq\.com$")
_BREEZY_HOST = re.compile(r"^(?P<board>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.breezy\.hr$")
_RESERVED_SLUGS = frozenset({
    "about", "apply", "careers", "home", "jobs", "privacy", "search", "terms", "www",
})
_WORKABLE_POST = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/j/[A-Za-z0-9]{4,32}(?:/apply)?/?$")
_WORKABLE_ROOT = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?$")
_SMR_ROOT = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?$")
_GEM_PATH = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})(?:/([A-Za-z0-9_-]{1,200}))?/?$")
_TEAMTAILOR_PATH = re.compile(r"^/(?:jobs(?:\.rss|/[1-9][0-9]{0,19}-[a-z0-9][a-z0-9-]{0,220})?)?/?$")
_PERSONIO_PATH = re.compile(r"^/(?:xml|job/[1-9][0-9]{0,19})?/?$")
_RECRUITEE_PATH = re.compile(
    r"^/(?:api/feeds/offers\.xml|(?:l/[a-z]{2}(?:-[a-zA-Z]{2})?/)?o/[a-z0-9][a-z0-9-]{0,249})?/?$"
)
_PINPOINT_PATH = re.compile(r"^/(?:postings\.json|en/postings/[a-f0-9-]{36})?/?$")
_BREEZY_PATH = re.compile(r"^/(?:json|p/[a-f0-9]{10,32}(?:-[a-z0-9][a-z0-9-]{0,159})?)?/?$")


@dataclass(frozen=True)
class ParsedBoardRoute:
    source: str
    identity: str
    route: ProductionTarget | SourceTarget | str
    kind: str  # "root" or "posting"


def _validate_public_https(url: str):
    if (
        not isinstance(url, str) or not 1 <= len(url) <= 512 or not url.isascii()
        or any(ord(ch) <= 32 or ord(ch) in {92, 127} for ch in url)
    ):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username or parsed.password
        or parsed.port not in {None, 443}
        or parsed.fragment
    ):
        return None
    return parsed


def _official_greenhouse_iframe(parsed) -> ParsedBoardRoute | None:
    if (
        parsed.netloc.casefold() not in {"boards.greenhouse.io", "job-boards.greenhouse.io"}
        or parsed.path != "/embed/job_board"
    ):
        return None
    try:
        query = parse_qs(parsed.query, strict_parsing=True, max_num_fields=2)
    except ValueError:
        return None
    boards = query.get("for", [])
    if set(query) != {"for"} or len(boards) != 1 or not _TOKEN.fullmatch(boards[0]):
        return None
    token = boards[0]
    if token.casefold() in _RESERVED_SLUGS:
        return None
    target = ProductionTarget(
        source="greenhouse",
        target_identity=f"greenhouse:{token}",
        coordinates={"board": token},
        company_hint=token,
    )
    return ParsedBoardRoute("greenhouse", target.target_identity.casefold(), target, "root")


def parse_review_board_url(url: str, *, company_hint: str | None = None) -> ParsedBoardRoute | None:
    """Parse a board root or posting URL for any of the 12 agreed ATS providers.

    Returns None for Rippling, BambooHR, EU Greenhouse roots, impostor hosts,
    or ambiguous URLs. Never performs network I/O or modifies production registries.
    """
    parsed = _validate_public_https(url)
    if parsed is None:
        return None
    host = (parsed.hostname or "").casefold()
    if host.endswith(("rippling.com", "bamboohr.com")):
        return None

    iframe = _official_greenhouse_iframe(parsed)
    if iframe is not None:
        if company_hint and isinstance(iframe.route, ProductionTarget):
            target = iframe.route.model_copy(update={"company_hint": company_hint})
            return ParsedBoardRoute(iframe.source, iframe.identity, target, iframe.kind)
        return iframe

    selection = _BOARD_ROOT_HOSTS.get(host)
    if selection is not None and not parsed.query:
        match = re.fullmatch(r"/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?", parsed.path)
        if match and match[1].casefold() not in _RESERVED_SLUGS:
            source, instance = selection
            token = match[1]
            coords = {"board": token} if instance is None else {"instance": instance, "site": token}
            identity = f"{source}:{token}" if instance is None else f"{source}:{instance}:{token}"
            target = ProductionTarget(
                source=source,
                target_identity=identity,
                coordinates=coords,
                company_hint=company_hint or token,
            )
            return ParsedBoardRoute(source, identity.casefold(), target, "root")

    candidate = candidate_from_url(url)
    if candidate is not None and candidate["source"] in ALL_PROVIDERS:
        hint = company_hint or candidate["company_hint"]
        target = ProductionTarget.model_validate(candidate | {"company_hint": hint})
        if (
            target.source != "workday"
            and target.target_identity.rsplit(":", 1)[-1].casefold() in _RESERVED_SLUGS
        ):
            return None
        return ParsedBoardRoute(target.source, target.target_identity.casefold(), target, "posting")

    if host == "jobs.smartrecruiters.com" and not parsed.query:
        match = _SMR_ROOT.fullmatch(parsed.path)
        if match and match[1].casefold() not in _RESERVED_SLUGS:
            board = match[1].casefold()
            target = ProductionTarget(
                source="smartrecruiters",
                target_identity=f"smartrecruiters:{board}",
                coordinates={"board": board},
                company_hint=company_hint or match[1],
            )
            return ParsedBoardRoute("smartrecruiters", target.target_identity, target, "root")

    if (wd := _WORKDAY_HOST.fullmatch(host)) and not parsed.query:
        parts = [part for part in parsed.path.split("/") if part]
        offset = 1 if parts and _LOCALE.fullmatch(parts[0].casefold()) else 0
        if len(parts) == offset + 1:
            try:
                config = WorkdayTargetConfig(host=host, tenant=wd["tenant"], site=parts[offset])
            except ValueError:
                return None
            target = ProductionTarget(
                source="workday",
                target_identity=f"workday:{config.board_id}",
                coordinates={"host": config.host, "tenant": config.tenant, "site": config.site},
                company_hint=company_hint or config.tenant,
            )
            return ParsedBoardRoute("workday", target.target_identity.casefold(), target, "root")

    if host == "apply.workable.com" and not parsed.query:
        post = _WORKABLE_POST.fullmatch(parsed.path)
        root = None if post else _WORKABLE_ROOT.fullmatch(parsed.path)
        match = post or root
        if match and match[1].casefold() not in _RESERVED_SLUGS:
            board = match[1].casefold()
            identity = f"workable:{board}"
            if board in WORKABLE_ALLOWED_BOARDS:
                route: ProductionTarget | SourceTarget = ProductionTarget(
                    source="workable",
                    target_identity=identity,
                    coordinates={"board": board},
                    company_hint=company_hint or match[1],
                )
            else:
                route = SourceTarget(board_id=board, company=company_hint or match[1])
            return ParsedBoardRoute("workable", identity, route, "posting" if post else "root")

    if host == "jobs.gem.com" and not parsed.query:
        match = _GEM_PATH.fullmatch(parsed.path)
        if match and match[1].casefold() not in _RESERVED_SLUGS:
            board = match[1].casefold()
            if not _SLUG.fullmatch(board):
                return None
            route = SourceTarget(board_id=board, company=company_hint or match[1])
            kind = "posting" if match[2] else "root"
            return ParsedBoardRoute("gem", f"gem:{board}", route, kind)

    if (
        (match := _PINPOINT_HOST.fullmatch(host)) and not parsed.query
        and _PINPOINT_PATH.fullmatch(parsed.path) and match["board"] not in _RESERVED_SLUGS
    ):
        board = match["board"]
        kind = "posting" if parsed.path.startswith("/en/postings/") else "root"
        return ParsedBoardRoute(
            "pinpoint",
            f"pinpoint:{board}",
            SourceTarget(board_id=board, company=company_hint or board),
            kind,
        )

    if (
        (match := _BREEZY_HOST.fullmatch(host)) and not parsed.query
        and _BREEZY_PATH.fullmatch(parsed.path) and match["board"] not in _RESERVED_SLUGS
    ):
        board = match["board"]
        kind = "posting" if parsed.path.startswith("/p/") else "root"
        return ParsedBoardRoute(
            "breezy",
            f"breezy:{board}",
            SourceTarget(board_id=board, company=company_hint or board),
            kind,
        )

    if match := _PERSONIO_HOST.fullmatch(host):
        valid_query = parsed.query in {"", "language=en"}
        if valid_query and _PERSONIO_PATH.fullmatch(parsed.path) and match["board"] not in _RESERVED_SLUGS:
            feed_url = f"https://{host}/xml?language=en"
            kind = "posting" if parsed.path.startswith("/job/") else "root"
            return ParsedBoardRoute("personio", f"personio:{host}", feed_url, kind)

    if (
        (match := _TEAMTAILOR_HOST.fullmatch(host)) and not parsed.query
        and _TEAMTAILOR_PATH.fullmatch(parsed.path) and match["board"] not in _RESERVED_SLUGS
    ):
        feed_url = f"https://{host}/jobs.rss"
        kind = "posting" if parsed.path.startswith("/jobs/") else "root"
        return ParsedBoardRoute("teamtailor", f"teamtailor:{host}", feed_url, kind)

    if host == "careers.tellent.com" and not parsed.query and _RECRUITEE_PATH.fullmatch(parsed.path):
        kind = "posting" if "/o/" in parsed.path else "root"
        return ParsedBoardRoute(
            "recruitee",
            "recruitee:careers.tellent.com",
            "https://careers.tellent.com/api/feeds/offers.xml",
            kind,
        )

    if (
        (match := _RECRUITEE_HOST.fullmatch(host)) and not parsed.query
        and _RECRUITEE_PATH.fullmatch(parsed.path) and match["board"] not in _RESERVED_SLUGS
    ):
        feed_url = f"https://{host}/api/feeds/offers.xml"
        kind = "posting" if "/o/" in parsed.path else "root"
        return ParsedBoardRoute("recruitee", f"recruitee:{host}", feed_url, kind)

    return None


def lever_identity_from_route(route: ProductionTarget) -> str:
    config = LeverTargetConfig.model_validate(route.coordinates)
    return f"lever:{config.board_id}"
