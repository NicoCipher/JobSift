"""Exact public Teamtailor job evidence, never verified delivery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from job_scout.application_proof import _HIDDEN_STYLE, _INERT, _VOID
from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.models import Job, MatchDecision, RemoteStatus
from job_scout.exact_jobposting_page import _ExactPage
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.operator_transport import transport_key
from job_scout.review_evidence import TeamtailorReviewEvidence, _compact, _stable_brief_fingerprint
from job_scout.storage.factory import create_repository
from job_scout.teamtailor_identity import exact_teamtailor_coordinates
from job_scout.workable_private_review import _aware_utc, _region_scope

TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS: frozenset[str] = frozenset()
_MAX_BYTES = 2_000_000
_PUBLICATION_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)


@dataclass(frozen=True)
class TeamtailorPublicationObservation:
    """Transient exact employer observation; neither form acceptance nor a delivery proof."""

    job: Job
    published_at: datetime
    modified_at: datetime | None
    observed_at: datetime
    application_url: str
    page_sha256: str


def _publication_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not _PUBLICATION_TIMESTAMP.fullmatch(raw):
        return None
    try:
        instant = datetime.fromisoformat(raw)
        if not timedelta(hours=-12) <= instant.utcoffset() <= timedelta(hours=14):
            return None
        return instant.astimezone(UTC)
    except (ValueError, OverflowError, TypeError):
        return None


class _TeamtailorPage(_ExactPage):
    def __init__(self, *, capture_visibility=False):
        super().__init__()
        self.published = []
        self.modified = []
        self.canonical = []
        self.has_base = False
        self.capture_visibility = capture_visibility
        self.visible_links: list[str] = []
        self._visibility: list[tuple[str, bool]] = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attr = dict(attrs)
        if self.capture_visibility:
            hidden = (
                "hidden" in attr or "inert" in attr or "disabled" in attr
                or (attr.get("aria-hidden") or "").lower() == "true"
                or (attr.get("aria-disabled") or "").lower() == "true"
                or _HIDDEN_STYLE.search(attr.get("style") or "") is not None
                or tag in _INERT or tag in {"details", "dialog"} and "open" not in attr
                or any(value for _, value in self._visibility)
            )
            if tag == "a" and not hidden and isinstance(attr.get("href"), str):
                self.visible_links.append(attr["href"])
            if tag not in _VOID:
                if len(self._visibility) >= 256:
                    raise ValueError("HTML nesting exceeded")
                self._visibility.append((tag, hidden))
        if tag == "base":
            self.has_base = True
        if tag in {"meta", "link"} and len(attrs) != len(attr):
            raise ValueError("ambiguous Teamtailor metadata attributes")
        if tag == "meta" and attr.get("property") in {"article:published_time", "article:modified_time"}:
            (self.published if attr["property"] == "article:published_time" else self.modified).append(
                attr.get("content"),
            )
        if tag == "link" and attr.get("rel") == "canonical":
            self.canonical.append(attr.get("href"))

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        for index in range(len(self._visibility)-1, -1, -1):
            if self._visibility[index][0] == tag:
                del self._visibility[index:]
                break


def approved_teamtailor_coordinates(url: object) -> tuple[str, str] | None:
    identity = exact_teamtailor_coordinates(url)
    if identity is None or identity[0] not in TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS:
        return None
    return identity


def known_teamtailor_withdrawal(lead, brief) -> tuple[str, str] | None:
    scope = _region_scope(brief)
    if scope is None or scope[0] != lead.region or lead.source_platform != "teamtailor":
        return None
    coordinates = approved_teamtailor_coordinates(lead.private_review_url)
    index = lead.source_posting_evidence
    if (
        coordinates is None or index.get("source_platform") != "teamtailor"
        or index.get("source_posting_id") != coordinates[1]
        or lead.provider_posting_id not in (None, coordinates[1])
    ):
        return None
    check = index.get("latest_application_check")
    outcome = check.get("result") if isinstance(check, dict) else None
    countries = index.get("observed_country_codes")
    reason = lead.rejection_reason
    negative = (
        reason == "closed_application" and outcome in ("closed", "broken")
        or reason == "posting_not_listed" and index.get("posting_status") in (
            "unlisted", "delisted", "not_listed", "closed", "removed", "expired",
        )
        or reason == "not_current" and index.get("observed_currentness") == "not_current"
        or reason == "stale_index_record" and index.get("observed_stale") is True
        or reason == "wrong_region" and isinstance(countries, (list, tuple))
        and bool(countries) and all(isinstance(code, str) for code in countries)
        and not (scope[1] & set(countries))
        or reason == "wrong_work_mode" and index.get("observed_work_arrangement") in (
            "hybrid", "onsite", "on_site",
        )
        or reason == "role_miss" and bool(lead.title.strip())
    )
    return (f"teamtailor:{coordinates[0]}", coordinates[1]) if negative else None


def _allowed_countries(detail):
    """Only explicit applicant countries; offices and description cannot widen them."""
    raw = detail.get("applicantLocationRequirements")
    items = raw if isinstance(raw, list) else [raw]
    if not items or len(items) > 40:
        return None
    countries = set()
    for item in items:
        if not isinstance(item, dict) or item.get("@type") != "Country":
            return None
        value = item.get("name")
        name = country_name(value) if isinstance(value, str) else None
        if not name:
            return None
        countries.add(name)
    return countries


def _observed_application_url(page, *, board, post, url):
    # The documented Teamtailor form route must actually appear on this
    # employer page. Never synthesize it or follow an external form link.
    # Accept only the exact supplied absolute or root-relative path.
    if page.has_base:
        return None
    expected = url + "/applications/new"
    path = urlsplit(expected).path
    observed = set()
    for href in page.visible_links:
        if href in (expected, path):
            observed.add(expected)
        elif href.startswith("/") and not href.startswith("//"):
            route = f"https://{board}.teamtailor.com{href}"
            if route.endswith("/applications/new") and exact_teamtailor_coordinates(route, allow_application=True):
                observed.add(route)
        elif href.endswith("/applications/new") and exact_teamtailor_coordinates(href, allow_application=True):
            observed.add(href)
    if observed != {expected} or exact_teamtailor_coordinates(expected, allow_application=True) != (board, post):
        return None
    return expected


def _typed_observation(page, *, board, post, url, brief, now, capture_publication=None, page_sha256=None, for_publication=False):
    scope = _region_scope(brief)
    if scope is None or page.chunk is not None or len(page.jobs) != 1:
        return "unavailable", None
    detail = page.jobs[0]
    identifier, organization = detail.get("identifier"), detail.get("hiringOrganization")
    if (
        not isinstance(identifier, dict) or not isinstance(organization, dict)
        or type(identifier.get("value")) not in (str, int) or str(identifier["value"]) != post
        or detail.get("url") not in (None, url)
        or not isinstance(organization.get("name"), str) or not organization["name"].strip()
        or identifier.get("name") not in (None, organization["name"])
        or page.canonical not in ([], [url])
    ):
        return "unavailable", None
    advertised = _aware_utc(detail.get("datePosted"))
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if (
        advertised is None or advertised > now or len(page.published) != 1
        or _aware_utc(page.published[0]) != advertised or len(page.modified) > 1
    ):
        return "unavailable", None
    edited = None
    if page.modified:
        edited = _aware_utc(page.modified[0])
        if edited is None or not advertised <= edited <= now:
            return "unavailable", None
    if now - advertised > max_age or (now - advertised == max_age and not for_publication):
        return "held", None
    if detail.get("validThrough") is not None:
        deadline = _aware_utc(detail["validThrough"])
        if deadline is None:
            return "unavailable", None
        if deadline <= now:
            return "held", None
    # A provider's directApply declaration is a promising signal, never proof
    # of open form or original vacancy. No actual application route is called.
    if detail.get("directApply") is not True:
        return "unavailable", None
    if detail.get("jobLocationType") != "TELECOMMUTE":
        return "held", None
    observed = _allowed_countries(detail)
    if not observed:
        return "unavailable", None
    region, eligible_scope = scope
    matched = tuple(sorted(code for code in eligible_scope if country_name(code) in observed))
    if not matched or len(matched) > 40:
        return "held", None
    title, description = detail.get("title"), detail.get("description")
    if not isinstance(title, str) or not title.strip() or not isinstance(description, str):
        return "unavailable", None
    description_text = html_to_text(description)
    if not description_text:
        return "unavailable", None
    job = Job(
        id=f"teamtailor-private:{board}:{post}", source="teamtailor",
        source_job_id=post, source_board_id=board, title=title,
        company=f"Teamtailor account: {board}", job_url=url, canonical_url=url,
        description_text=description_text, description_html=description,
        eligible_countries=observed, remote_status=RemoteStatus.REMOTE,
        location_text="; ".join(sorted(observed)),
        posted_at=advertised, discovered_at=now, last_seen_at=now,
        content_fingerprint=hashlib.sha256(description.encode()).hexdigest(),
        raw_metadata={"review_only": True},
    )
    if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return "held", None
    if capture_publication is not None:
        # Leave the normal encrypted Review behavior exactly as before.
        # This optional in-process observation is available only when both
        # publication timestamps are precise and the exact form anchor is
        # present. Ordinary modified timestamps are metadata, not freshness.
        published = _publication_timestamp(detail.get("datePosted"))
        article = _publication_timestamp(page.published[0])
        modified = _publication_timestamp(page.modified[0]) if page.modified else None
        application = _observed_application_url(page, board=board, post=post, url=url)
        if (
            published == advertised == article
            and (not page.modified or modified == edited)
            and application is not None
        ):
            if page_sha256 is None:
                return "unavailable", None
            content_identity = hashlib.sha256(description_text.encode()).hexdigest()
            fingerprint = hashlib.sha256(json.dumps([
                title, description_text, sorted(observed), organization["name"],
            ], separators=(",", ":")).encode()).hexdigest()
            job = Job.model_validate({
                **job.model_dump(mode="json"),
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"teamtailor:{board}:{post}")),
                "company": organization["name"].strip(), "apply_url": application,
                "content_fingerprint": fingerprint,
                "raw_metadata": {
                    "review_only": True, "provider_posting_id": post, "board": board,
                    "published_at": advertised.isoformat(), "article_published_at": article.isoformat(),
                    "modified_at": modified.isoformat() if modified is not None else None,
                    "organization": organization["name"].strip(), "content_identity": content_identity,
                    "page_sha256": page_sha256, "directApply": True,
                    "jobLocationType": "TELECOMMUTE", "applicant_countries": sorted(observed),
                },
            })
            capture_publication(TeamtailorPublicationObservation(
                job=job, published_at=advertised, modified_at=modified,
                observed_at=now.astimezone(UTC), application_url=application, page_sha256=page_sha256,
            ))
    if now - advertised == max_age:
        return "review", None
    return "review", TeamtailorReviewEvidence(
        board=board, provider_posting_id=post, canonical_url=url,
        title=_compact(title, 160), employer=f"Teamtailor account: {board}",
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=region, countries_matching_scope=matched, observed_at=now,
        advertised_at=advertised, expires_at=min(now + timedelta(hours=6), advertised + max_age),
    )


def observe_exact_teamtailor_review(
    *, posting_url, brief, now, client,
    capture_publication: Callable[[TeamtailorPublicationObservation], None] | None = None,
    publication_boards: frozenset[str] | None = None,
):
    for_publication = publication_boards is not None
    coordinates = exact_teamtailor_coordinates(posting_url) if for_publication else approved_teamtailor_coordinates(posting_url)
    if for_publication and (capture_publication is None or coordinates is None or coordinates[0] not in publication_boards):
        return "unavailable", None, 0
    if coordinates is None or now.utcoffset() is None or _region_scope(brief) is None:
        return "unavailable", None, 0
    board, post = coordinates
    try:
        with client.stream("GET", posting_url, follow_redirects=False,
                           **({"headers": {"Accept-Encoding": "identity"}, "auth": None} if for_publication else {})) as response:
            if response.history or str(response.url) != posting_url:
                return "unavailable", None, 1
            if response.status_code == 410:
                return "held", None, 1
            if response.status_code in (403, 429) or response.status_code >= 500 or "retry-after" in response.headers:
                return "retry", None, 1
            if response.status_code != 200 or response.headers.get(
                "content-type", ""
            ).split(";")[0].strip().lower() != "text/html":
                return "unavailable", None, 1
            lengths = response.headers.get_list("content-length")
            if for_publication and (
                response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                or "content-range" in response.headers or lengths and (
                    len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                    or len(lengths[0]) > 8 or not 0 < int(lengths[0]) <= _MAX_BYTES
                    or "transfer-encoding" in response.headers
                )
            ):
                return "unavailable", None, 1
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_BYTES:
                    return "unavailable", None, 1
            if for_publication and (not body or lengths and len(body) != int(lengths[0])):
                return "unavailable", None, 1
            page = _TeamtailorPage(capture_visibility=capture_publication is not None)
            page.feed(body.decode("utf-8"))
            page.close()
            status, evidence = _typed_observation(
                page, board=board, post=post, url=posting_url, brief=brief, now=now,
                capture_publication=capture_publication,
                page_sha256=hashlib.sha256(body).hexdigest() if capture_publication is not None else None,
                for_publication=for_publication,
            )
            return status, evidence, 1
    except httpx.HTTPError:
        return "retry", None, 1
    except (UnicodeError, ValueError, TypeError, RecursionError):
        return "unavailable", None, 1


def run_manual_teamtailor_review(
    *, database: Path, client_id: str, profile_id: str, posting_url: str,
    now: datetime | None = None, http_client: httpx.Client | None = None,
) -> dict[str, object]:
    result = {"mode": "manual_teamtailor_private_review", "status": "unavailable", "employer_requests": 0}
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    coordinates = approved_teamtailor_coordinates(posting_url)
    if key is None or coordinates is None or now is not None and now.utcoffset() is None:
        return result
    board, post = coordinates
    try:
        repo = create_repository(database, initialized_only=True)
        private = DeferredReviewStore(repo, profile_id=profile_id, key=key)
        brief = private.load_registered_brief(client_id)
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        own_client = http_client is None
        client = http_client or httpx.Client(timeout=httpx.Timeout(12.0))
        try:
            status, evidence, count = observe_exact_teamtailor_review(
                posting_url=posting_url, brief=brief, now=observed_at, client=client,
            )
        finally:
            if own_client:
                client.close()
        result["employer_requests"] = count
        if status not in {"held", "review"}:
            return result
        result["review_links_added"] = private.stash(
            brief=brief, items=(evidence,) if evidence is not None else (),
            withdrawn=() if evidence is not None else ((f"teamtailor:{board}", post),),
            observed_at=observed_at,
        )
        visible = evidence is not None and any(
            item.provider == "teamtailor" and item.board == board and item.provider_posting_id == post
            for item in private.read(as_of=observed_at)
        )
        result["status"] = "private_review_available" if visible else "held"
        return result
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        return result
