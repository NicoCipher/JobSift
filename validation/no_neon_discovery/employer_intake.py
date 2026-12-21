"""Bounded discovery from an explicitly vetted employer careers page."""

from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from job_scout.domain.models import SourceTarget
from job_scout.production_registry import ProductionTarget
from validation.no_neon_discovery.board_plan import ALL_PROVIDERS
from validation.no_neon_discovery.provider_routing import parse_review_board_url
from validation.no_neon_discovery.source_cycle import DiscoveryRead, run_source_cycle
from validation.no_neon_discovery.source_routes import existing_readers

MAX_PAGE = 400_000
MAX_LINKS = 1_200
SOURCES = ALL_PROVIDERS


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
    route: ProductionTarget | SourceTarget | str | None = None
    reason: str | None = None
    source: str | None = None
    identity: str | None = None


def _route_coordinates(route):
    if isinstance(route, ProductionTarget):
        return route.coordinates
    if isinstance(route, SourceTarget):
        return {"board_id": route.board_id}
    return {"feed_url": route}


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
            _public_https(href)
        except ValueError:
            continue
        parsed = parse_review_board_url(href, company_hint=page.company)
        if parsed is None or parsed.source not in SOURCES:
            continue
        key = parsed.identity
        if key in found and _route_coordinates(found[key].route) != _route_coordinates(parsed.route):
            return Intake("partial", 1, reason="conflicting_board_links")
        found[key] = parsed
    if len(found) != 1:
        return Intake(
            "partial" if found else "success", 1,
            reason="multiple_boards" if found else "no_supported_direct_link",
        )
    only = next(iter(found.values()))
    return Intake("success", 1, only.route, source=only.source, identity=only.identity)


def run_with_employer_intake(
    history, *, page, http, catalog, brief, now, run, budget, provider_caps, make_readers=existing_readers,
    allowed_providers=ALL_PROVIDERS,
):
    """Add the newly found route in this run's isolated catalog before one capped review."""
    if (
        type(budget) is not int or not 2 <= budget <= 1_200 or now.utcoffset() is None
        or not provider_caps or not set(provider_caps) <= set(allowed_providers)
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
    if intake.route is not None and intake.source in provider_caps and intake.identity is not None:
        key = intake.identity
        existing = routes.get(key)
        if existing is not None and _route_coordinates(existing[1]) != _route_coordinates(intake.route):
            raise ValueError("discovery conflicts with a reviewed route")
        if existing is None:
            routes[key] = (intake.source, intake.route)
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
        allowed_providers=allowed_providers,
    )
    return result | {"discovery_reason": intake.reason}, routes
