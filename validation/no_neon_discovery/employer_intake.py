"""Bounded discovery from an explicitly vetted employer careers page."""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx

from job_scout.production_registry import ProductionTarget
from job_scout.source_discovery import candidate_from_url
from validation.no_neon_discovery.search import _board_root_target
from validation.no_neon_discovery.source_cycle import DiscoveryRead, run_source_cycle
from validation.no_neon_discovery.source_routes import existing_readers

MAX_PAGE = 400_000
MAX_LINKS = 1_200
SOURCES = frozenset({"greenhouse", "ashby", "lever"})


def _public_https(url):
    if (
        not isinstance(url, str) or not 1 <= len(url) <= 512 or not url.isascii()
        or any(ord(char) <= 32 or ord(char) in {92, 127} for char in url)
    ):
        raise ValueError("invalid HTTPS route")
    result = urlsplit(url)
    if (
        result.scheme != "https" or not result.hostname or result.username or result.password
        or result.port is not None or result.fragment
    ):
        raise ValueError("invalid HTTPS route")
    return result


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        attribute = {"a": "href", "iframe": "src"}.get(tag)
        if attribute:
            for key, value in attrs:
                if key == attribute and value:
                    if len(self.hrefs) >= MAX_LINKS:
                        raise ValueError("careers page has too many links")
                    self.hrefs.append(value)


@dataclass(frozen=True)
class EmployerPage:
    company: str
    vetted_host: str
    careers_url: str


@dataclass(frozen=True)
class Intake:
    status: str
    requests: int
    route: ProductionTarget | None = None
    reason: str | None = None


def _official_iframe_root(parsed):
    if (
        parsed.netloc not in {"boards.greenhouse.io", "job-boards.greenhouse.io"}
        or parsed.path != "/embed/job_board"
    ):
        return None
    query = parse_qs(parsed.query, strict_parsing=True, max_num_fields=2)
    boards = query.get("for", [])
    if set(query) != {"for"} or len(boards) != 1:
        return None
    token = boards[0]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", token):
        return None
    return _board_root_target(urlsplit(f"https://job-boards.greenhouse.io/{token}"))


def inspect_employer_page(page: EmployerPage, *, client: httpx.Client) -> Intake:
    """Read one vetted employer page; linked ATS addresses are low-trust candidates."""
    if (
        not page.company.strip() or not 1 <= len(page.company) <= 180
        or _public_https(page.careers_url).hostname != page.vetted_host
    ):
        raise ValueError("careers URL is outside vetted employer host")
    headers = {"Accept": "text/html", "Accept-Encoding": "identity"}
    try:
        with client.stream("GET", page.careers_url, follow_redirects=False, headers=headers) as r:
            if str(r.url) != page.careers_url or r.history or r.is_redirect:
                return Intake("failed", 1, reason="redirect_or_wrong_page")
            if r.status_code != 200:
                return Intake("failed", 1, reason="unexpected_http_status")
            if r.headers.get("Content-Encoding", "identity").casefold() != "identity":
                return Intake("failed", 1, reason="unexpected_response_encoding")
            if r.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold() != "text/html":
                return Intake("failed", 1, reason="unexpected_content_type")
            buf = bytearray()
            for block in r.iter_bytes(chunk_size=32_768):
                if len(buf) + len(block) > MAX_PAGE:
                    return Intake("failed", 1, reason="response_size_cap")
                buf.extend(block)
        parser = _Links()
        parser.feed(buf.decode("utf-8"))
        parser.close()
    except httpx.HTTPError:
        return Intake("failed", 1, reason="network_error")
    except (UnicodeError, ValueError):
        return Intake("failed", 1, reason="unreadable_or_link_limit")
    found = {}
    for href in parser.hrefs:
        try:
            parsed = _public_https(href)
            root = _board_root_target(parsed) or _official_iframe_root(parsed)
            current = root.model_dump() if root else candidate_from_url(href)
        except ValueError:
            continue
        if not current or current["source"] not in SOURCES:
            continue
        route = ProductionTarget.model_validate(current | {"company_hint": page.company})
        if route.target_identity.rsplit(":", 1)[-1].casefold() in {
            "about", "apply", "careers", "home", "jobs", "privacy", "search", "terms",
        }:
            continue
        key = route.target_identity.casefold()
        if key in found and found[key].coordinates != route.coordinates:
            return Intake("partial", 1, reason="conflicting_board_links")
        found[key] = route
    if len(found) != 1:
        return Intake(
            "partial" if found else "success", 1,
            reason="multiple_boards" if found else "no_supported_direct_link",
        )
    return Intake("success", 1, next(iter(found.values())))


def run_with_employer_intake(
    history, *, page, http, catalog, brief, now, run, budget, provider_caps, make_readers=existing_readers,
):
    """Add the newly found route in this run's isolated catalog before one capped review."""
    if (
        type(budget) is not int or not 2 <= budget <= 1_200 or now.utcoffset() is None
        or not provider_caps or not set(provider_caps) <= SOURCES
        or any(type(n) is not int or not 1 <= n <= 50 for n in provider_caps.values())
        or sum(provider_caps.values()) > 50
    ):
        raise ValueError("invalid employer review budget")
    routes = dict(catalog)
    # No unexplained missing prior routes may trigger a new network read.
    if any(routes.get(b.identity, (None,))[0] != b.source for b in history.evidence(now)):
        raise ValueError("existing board is missing a reviewed route")
    if not isinstance(run, str) or not 1 <= len(run) <= 113:
        raise ValueError("invalid employer cycle identity")
    history.claim_cycle("intake:" + run, prior_run=run)
    intake = inspect_employer_page(page, client=http)
    found = ()
    if intake.route is not None and intake.route.source in provider_caps:
        route = intake.route
        key = route.target_identity.casefold()
        existing = routes.get(key)
        if existing is not None and existing[1].coordinates != route.coordinates:
            raise ValueError("discovery conflicts with a reviewed route")
        if existing is None:
            routes[key] = (route.source, route)
        found = (key,)
    active_catalog = {key: pair for key, pair in routes.items() if pair[0] in provider_caps}
    readers, costs = make_readers(active_catalog, brief, now)
    active_caps = {source: provider_caps[source] for source in readers}
    result = run_source_cycle(
        history, run=run, now=now,
        discover=lambda _: DiscoveryRead(intake.requests, intake.status, found),
        sources={key: v[0] for key, v in routes.items()}, readers=readers,
        per_board_request_cost=costs, provider_caps=active_caps,
        total_requests=budget, discovery_requests=1,
    )
    return result | {"discovery_reason": intake.reason}, routes
