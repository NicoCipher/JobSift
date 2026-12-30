"""Provider-specific evidence preparation; no requests, storage or delivery.

Inputs must be trusted in-process employer observations collected under the
caller's existing bounded request authorization. The resulting job is only a
candidate for shared history and application-form proof, not a verified job.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx
from pydantic import HttpUrl

from job_scout.collectors.workable import WorkableCollector, _original_day
from job_scout.domain.models import Job, MatchDecision, RemoteStatus, SearchBrief, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import content_fingerprint, html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.workable_identity import exact_workable_coordinates
from job_scout.workable_private_review import _aware_utc, _document_day, _region_scope

_MAX_BODY = 2 * 1024 * 1024


@dataclass(frozen=True)
class WorkablePublicationObservation:
    status: str
    candidate: Job | None = None


def _body(response: httpx.Response, url: str, kind: str) -> bytes | None:
    """Only consume already-buffered exact responses; never initiate a read."""
    try:
        raw = response.content
        if (
            response.status_code != 200 or response.history or str(response.url) != url
            or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != kind
            or "content-range" in response.headers or not 0 < len(raw) <= _MAX_BODY
        ):
            return None
        return raw
    except (RuntimeError, httpx.ResponseNotRead):
        return None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous detail")
        result[key] = value
    return result


class _ApplicationAnchor(HTMLParser):
    """Conservatively accept a visible exact application anchor only."""

    def __init__(self, vacancy: str, identity: tuple[str, str]):
        super().__init__(convert_charrefs=True)
        self.vacancy = vacancy
        self.identity = identity
        self.stack: list[tuple[str, bool]] = []
        self.links: set[str] = set()
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if len(a) != len(attrs) or tag == "base":
            self.invalid = True
        style = (a.get("style") or "").replace(" ", "").lower()
        hidden = (
            "hidden" in a or "inert" in a or "disabled" in a
            or (a.get("aria-hidden") or "").lower() == "true"
            or (a.get("aria-disabled") or "").lower() == "true"
            or bool(re.search(r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|opacity\s*:\s*0(?:;|$)", style))
            or tag in {"script", "style", "template", "noscript", "iframe", "head", "svg", "object"}
            or tag in {"dialog", "details"} and "open" not in a
            or any(value for _, value in self.stack)
        )
        if tag == "a" and not hidden:
            href = a.get("href")
            if isinstance(href, str) and href.isascii() and not any(c.isspace() for c in href) and "\\" not in href:
                route = urljoin(self.vacancy, href)
                coordinates = exact_workable_coordinates(route)
                if coordinates is not None and route.rstrip("/").endswith("/apply"):
                    if coordinates != self.identity:
                        self.invalid = True
                    else:
                        self.links.add(route)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            if len(self.stack) >= 256:
                raise ValueError("HTML nesting exceeded")
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def prepare_workable_publication(
    *, target: SourceTarget, posting_url: str, widget_response_url: str, widget_row: dict,
    detail_response: httpx.Response, vacancy_response: httpx.Response, brief: SearchBrief,
    now: datetime, widget_observed_at: datetime, detail_observed_at: datetime,
    vacancy_observed_at: datetime,
) -> WorkablePublicationObservation:
    """Prepare one exact candidate; caller must still prove history and open form.

    The widget row is a previously observed public employer row (not index
    data). Do not fetch a board solely for this helper. Later-day publication
    is held: the current Workable contract does not prove a genuine repost.
    """
    identity = exact_workable_coordinates(posting_url)
    scope = _region_scope(brief)
    if identity is None or now.utcoffset() is None or scope is None:
        return WorkablePublicationObservation("identity_unproven")
    observations = (widget_observed_at, detail_observed_at, vacancy_observed_at)
    if any(at.utcoffset() is None or not timedelta(0) <= now - at <= timedelta(hours=6) for at in observations):
        return WorkablePublicationObservation("observation_expired")
    board, code = identity
    if board != target.board_id or widget_response_url != f"https://apply.workable.com/api/v1/widget/accounts/{board}":
        return WorkablePublicationObservation("identity_unproven")
    if not isinstance(widget_row, dict) or widget_row.get("shortcode") != code:
        return WorkablePublicationObservation("identity_unproven")
    date = _original_day(widget_row)
    if date is None:
        return WorkablePublicationObservation("publication_unproven")
    raw = _body(detail_response, f"https://apply.workable.com/api/v2/accounts/{board}/jobs/{code}", "application/json")
    if raw is None:
        return WorkablePublicationObservation("detail_unproven")
    try:
        detail = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(detail, dict) or detail.get("shortcode") != code:
            return WorkablePublicationObservation("identity_unproven")
        if detail.get("state") != "published" or detail.get("isInternal") is not False:
            return WorkablePublicationObservation("publication_unproven")
        title = detail.get("title")
        if not isinstance(title, str) or not title.strip() or title.strip() != widget_row.get("title"):
            return WorkablePublicationObservation("identity_unproven")
        instant = _aware_utc(detail.get("published"))
        if instant is None or instant.date() != date or any(at < instant for at in observations):
            return WorkablePublicationObservation("publication_unproven")
        for key in ("created_at", "published_on"):
            if key not in detail:
                continue
            value = detail[key]
            precise = _aware_utc(value)
            if _document_day(value) != date or (
                precise is not None and (precise > now or key == "created_at" and precise > instant
                                         or key == "published_on" and precise != instant)
            ):
                return WorkablePublicationObservation("publication_unproven")
        max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
        if not timedelta(0) <= now - instant <= max_age:
            return WorkablePublicationObservation("rejected_freshness")
        if not isinstance(detail.get("locations"), list) or not any(
            isinstance(value := detail.get(key), str) and html_to_text(value)
            for key in ("description", "requirements")
        ):
            return WorkablePublicationObservation("rejected_brief")
        # Require explicit, unambiguous official applicant country evidence.
        for location in detail["locations"]:
            if not isinstance(location, dict) or location.get("hidden") is not False:
                continue
            cc, label = location.get("countryCode"), location.get("country")
            from_code = country_name(cc) if isinstance(cc, str) else None
            from_label = country_name(label) if isinstance(label, str) else None
            if (cc and not from_code) or (label and not from_label) or (
                from_code and from_label and from_code != from_label
            ):
                return WorkablePublicationObservation("rejected_brief")
        # Existing normalizer's native midnight precision is untouched.
        job = WorkableCollector._normalize(target, board, code, title.strip(), widget_row, detail, date, now)
        if widget_row.get("telecommuting") is False or job.remote_status is not RemoteStatus.REMOTE or not (
            {country_name(code) for code in scope[1]} & job.eligible_countries
        ):
            return WorkablePublicationObservation("rejected_brief")
        fingerprint = content_fingerprint(
            title=job.title, description=job.description_text, location=job.location_text,
            employment_type=job.employment_type,
        )
        job = job.model_copy(update={
            "posted_at": instant, "discovered_at": now, "last_seen_at": now,
            "content_fingerprint": hashlib.sha256(f"{fingerprint}|{job.remote_status.value}|{instant}".encode()).hexdigest(),
            "raw_metadata": {**job.raw_metadata, "publication_observation_only": True, "review_only": True,
                             "date_precision": "instant", "accepting_application_verified": False,
                             "published": instant.isoformat()},
        })
        if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
            return WorkablePublicationObservation("rejected_brief")
        vacancy = str(job.canonical_url)
        page = _body(vacancy_response, vacancy, "text/html")
        if page is None:
            return WorkablePublicationObservation("exact_form_route_unproven")
        parser = _ApplicationAnchor(vacancy, identity)
        parser.feed(page.decode("utf-8"))
        parser.close()
        if parser.invalid or len(parser.links) != 1:
            return WorkablePublicationObservation("exact_form_route_unproven")
        job = job.model_copy(update={"apply_url": HttpUrl(next(iter(parser.links)))})
        return WorkablePublicationObservation("candidate_awaiting_shared_proof", job)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return WorkablePublicationObservation("detail_unproven")
