"""One exact Breezy public vacancy for existing private Review only."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import httpx

from job_scout.breezy_identity import breezy_structured_identity_matches, exact_breezy_coordinates
from job_scout.collectors.breezy import _applicant_countries
from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.models import Job, MatchDecision, RemoteStatus
from job_scout.exact_jobposting_page import _ExactPage
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.operator_transport import transport_key
from job_scout.review_evidence import BreezyReviewEvidence, _compact, _stable_brief_fingerprint
from job_scout.storage.factory import create_repository
from job_scout.teamtailor_private_review import _TeamtailorPage
from job_scout.workable_private_review import _aware_utc, _region_scope

# No employers are approved by shipping this private Review adapter.
BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS: frozenset[str] = frozenset()
_MAX_BYTES = 2_000_000


class _BreezyPage(_ExactPage):
    """A canonical tag, if present, must not contradict the structured identity."""

    def __init__(self):
        super().__init__()
        self.canonical: list[str | None] = []
        self.has_base = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attr = dict(attrs)
        if tag == "base":
            self.has_base = True
        if tag == "link":
            if len(attr) != len(attrs):
                raise ValueError("ambiguous Breezy link attributes")
            rel = attr.get("rel")
            if isinstance(rel, str) and "canonical" in rel.casefold().split():
                self.canonical.append(attr.get("href"))


class _BreezyVisibilityPage(_TeamtailorPage):
    """Preserve strict visibility/metadata checks and Breezy canonical token matching."""

    def __init__(self):
        super().__init__(capture_visibility=True)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "link":
            attr = dict(attrs)
            rel = attr.get("rel")
            # The inherited parser already records the literal canonical token.
            # Catch every other case-insensitive token without recording it twice.
            if isinstance(rel, str) and rel != "canonical" and "canonical" in rel.casefold().split():
                self.canonical.append(attr.get("href"))


def approved_breezy_coordinates(url: object) -> tuple[str, str] | None:
    identity = exact_breezy_coordinates(url)
    if identity is None or identity[0] not in BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS:
        return None
    return identity


def known_breezy_withdrawal(lead, brief) -> tuple[str, str] | None:
    """Trusted exact negative index evidence can only retract its own Review card."""
    scope = _region_scope(brief)
    if scope is None or scope[0] != lead.region or lead.source_platform != "breezy":
        return None
    coordinates = approved_breezy_coordinates(lead.private_review_url)
    index = lead.source_posting_evidence
    if (
        coordinates is None or index.get("source_platform") != "breezy"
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
    return (f"breezy:{coordinates[0]}", coordinates[1]) if negative else None


def _typed_observation(page, *, board, post, url, brief, now, capture_publication=None, page_sha256=None, diagnostic=None, allow_undated_review_hint=False, undated_review_title=None):
    def fail(status, reason):
        if diagnostic is not None:
            diagnostic(reason)
        return status, None

    scope = _region_scope(brief)
    if scope is None:
        return fail("unavailable", "scope_unproven")
    # An anchor identifies a route, not proof the form accepts applications.
    if page.chunk is not None or len(page.jobs) != 1:
        return fail("unavailable", "structured_posting_unproven")
    detail = page.jobs[0]
    identifier, structured_url = detail.get("identifier"), detail.get("url")
    # Unlike the board reader, this exact observer has no list row to
    # corroborate the title. Require a structured ID or canonical posting
    # URL and reject all contradictory identity/slug signals.
    if not breezy_structured_identity_matches(
        identifier, structured_url, page.canonical, url=url, has_base=page.has_base,
    ):
        return fail("unavailable", "posting_identity_unproven")
    if not any(
        isinstance(href, str) and not any(ord(ch) <= 32 or ch == "\\" for ch in href)
        and exact_breezy_coordinates(urljoin(url, href), allow_application=True) == (board, post)
        and urljoin(url, href) == url + "/apply"
        for href in page.links
    ):
        return fail("unavailable", "exact_application_route_unproven")
    title, description = detail.get("title"), detail.get("description")
    if not isinstance(title, str) or not title.strip() or not isinstance(description, str):
        return fail("unavailable", "role_content_unproven")
    description_text = html_to_text(description)
    if not description_text:
        return fail("unavailable", "role_content_unproven")
    advertised = _aware_utc(detail.get("datePosted"))
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    # A source-only report may retain an undated official vacancy for human
    # Review, but only after the remaining native negative and match checks.
    # Other callers keep the existing early hold, and future dates never qualify.
    missing_publication = detail.get("datePosted") is None
    if (advertised is not None and advertised > now or advertised is None and not (
            missing_publication and allow_undated_review_hint is True and diagnostic is not None)):
        return fail("unavailable", "publication_time_unproven")
    if missing_publication and (not isinstance(undated_review_title, str)
            or title.strip().casefold() != undated_review_title.strip().casefold()):
        return fail("unavailable", "posting_identity_unproven")
    # Only a timezone-aware structured page date is accepted. Neither a
    # feed activation date nor a date-only hint proves freshness. The parent
    # vacancy and genuine repost identity remain unbound.
    if advertised is not None and (now - advertised > max_age or (now - advertised == max_age and capture_publication is None)):
        return fail("held", "stale_publication")
    deadline = None
    if detail.get("validThrough") is not None:
        deadline = _aware_utc(detail["validThrough"])
        if deadline is None:
            return fail("unavailable", "deadline_time_unproven")
        if deadline <= now:
            return fail("held", "expired_deadline")
    if detail.get("jobLocationType") != "TELECOMMUTE":
        return (fail("held", "explicit_nonremote") if detail.get("jobLocationType") in ("HYBRID", "ONSITE", "ON_SITE")
                else fail("unavailable", "remote_authority_unproven"))
    raw_countries = detail.get("applicantLocationRequirements")
    if isinstance(raw_countries, list) and len(raw_countries) > 40:
        return fail("unavailable", "country_scope_unproven")
    observed = _applicant_countries(detail)
    if not observed:
        return fail("unavailable", "country_scope_unproven")
    region, eligible_scope = scope
    matched = tuple(sorted(code for code in eligible_scope if country_name(code) in observed))
    if not matched or len(matched) > 40:
        return fail("held", "explicit_wrong_country" if not matched else "country_scope_unproven")
    job = Job(
        id=f"breezy-private:{board}:{post}", source="breezy", source_job_id=post,
        source_board_id=board, title=title, company=f"Breezy account: {board}",
        job_url=url, canonical_url=url, description_text=description_text, description_html=description,
        eligible_countries=observed, remote_status=RemoteStatus.REMOTE,
        location_text="; ".join(sorted(observed)),
        posted_at=advertised, discovered_at=now, last_seen_at=now,
        content_fingerprint=hashlib.sha256(description.encode()).hexdigest(),
        raw_metadata={"review_only": True},
    )
    # Transient matcher object only. Never persist or use as verified freshness.
    decision = match_job(job, brief).decision
    if decision is not MatchDecision.STRONG_MATCH:
        return fail("held", "explicit_match_rejected" if decision is MatchDecision.REJECT else "match_unproven")
    if missing_publication:
        # Never create native evidence, publication or acceptance proof from
        # this missing date. Only the encrypted disposable Review report may
        # display the independently matched official board coordinate.
        return fail("unavailable", "reviewable_publication_time_unproven")
    if capture_publication is not None:
        from job_scout.teamtailor_private_review import _publication_timestamp

        organization = detail.get("hiringOrganization")
        company = organization.get("name") if isinstance(organization, dict) else None
        published = _publication_timestamp(detail.get("datePosted"))
        modified = _publication_timestamp(detail.get("dateModified")) if detail.get("dateModified") is not None else None
        visible = {urljoin(url, href) for href in getattr(page,"visible_links", ()) if "/apply" in href}
        if (isinstance(company,str) and company.strip() and published == advertised and page_sha256
                and visible == {url+"/apply"} and not getattr(page,"has_base",False)
                and (not page.published or len(page.published)==1 and _publication_timestamp(page.published[0])==published)
                and (not page.modified or len(page.modified)==1 and modified is not None and _publication_timestamp(page.modified[0])==modified)
                and (detail.get("dateModified") is None or modified is not None and published <= modified <= now)
                and (detail.get("validThrough") is None or _publication_timestamp(detail.get("validThrough")) == deadline)):
            identity = hashlib.sha256(description_text.encode()).hexdigest()
            fingerprint = hashlib.sha256(json.dumps([company,title,identity,sorted(observed)],separators=(",", ":")).encode()).hexdigest()
            captured = Job.model_validate(job.model_dump() | {"apply_url":url+"/apply", "company":company,"description_html":description,
                "content_fingerprint":fingerprint, "raw_metadata":{"review_only":True,"board":board,
                "provider_posting_id":post,"organization":company,"jobLocationType":"TELECOMMUTE",
                "applicant_countries":sorted(observed),"content_identity":identity,"published_at":published.isoformat(),
                "modified_at":modified.isoformat() if modified else None,"valid_through":deadline.isoformat() if deadline else None,
                "page_sha256":page_sha256}})
            if match_job(captured,brief).decision is MatchDecision.STRONG_MATCH:
                capture_publication(captured)
    if now - advertised == max_age:
        return "review", None
    return "review", BreezyReviewEvidence(
        board=board, provider_posting_id=post, canonical_url=url,
        title=_compact(title, 160), employer=f"Breezy account: {board}",
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=region, countries_matching_scope=matched, observed_at=now,
        advertised_at=advertised, expires_at=min(now + timedelta(hours=6), advertised + max_age),
    )


def observe_exact_breezy_review(*, posting_url, brief, now, client, capture_publication=None, publication_boards=None, diagnostic=None, capture_structure=None, allow_undated_review_hint=False, undated_review_title=None):
    """One no-redirect GET to the exact vacancy. No board or form traversal."""
    def fail(status, reason, requests):
        if diagnostic is not None:
            diagnostic(reason)
        return status, None, requests

    strict_page = capture_publication is not None or capture_structure is not None
    if capture_structure is not None and (capture_publication is not None or publication_boards is None):
        return fail("unavailable", "scope_unproven", 0)
    coordinates = approved_breezy_coordinates(posting_url) if publication_boards is None else exact_breezy_coordinates(posting_url)
    if (coordinates is None or now.utcoffset() is None or _region_scope(brief) is None
            or publication_boards is not None and coordinates[0] not in publication_boards):
        return fail("unavailable", "scope_unproven", 0)
    board, post = coordinates
    try:
        # Publication proof requires an unencoded, bounded response body.
        # Ask for the format we actually accept, as the other ATSs do.
        with client.stream("GET", posting_url, follow_redirects=False,
                           **({"headers": {"Accept-Encoding": "identity"}, "auth": None}
                              if strict_page else {})) as response:
            if response.history or str(response.url) != posting_url:
                return fail("unavailable", "response_identity_unproven", 1)
            if response.status_code == 410:
                return fail("held", "exact_posting_gone", 1)
            if response.status_code in (403, 429) or response.status_code >= 500 or "retry-after" in response.headers:
                return fail("retry", "provider_retry", 1)
            if response.status_code != 200 or response.headers.get(
                "content-type", ""
            ).split(";")[0].strip().lower() != "text/html":
                return fail("unavailable", "response_contract_unproven", 1)
            lengths = response.headers.get_list("content-length")
            if strict_page and (
                response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                or "content-range" in response.headers or lengths and (
                    len(lengths)!=1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                    or len(lengths[0])>8 or not 0<int(lengths[0])<=_MAX_BYTES or "transfer-encoding" in response.headers)
            ):
                return fail("unavailable", "response_contract_unproven", 1)
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_BYTES:
                    return fail("unavailable", "response_body_unproven", 1)
            if strict_page:
                if not body or lengths and len(body)!=int(lengths[0]):
                    return fail("unavailable", "response_body_unproven", 1)
                page = _BreezyVisibilityPage()
            else:
                page = _BreezyPage()
            page.feed(body.decode("utf-8"))
            page.close()
            if capture_structure is not None:
                capture_structure(page)
                return "structure_observed", None, 1
            status, evidence = _typed_observation(page, board=board, post=post, url=posting_url, brief=brief, now=now,
                                                  capture_publication=capture_publication,page_sha256=hashlib.sha256(body).hexdigest(),diagnostic=diagnostic,
                                                  allow_undated_review_hint=allow_undated_review_hint,undated_review_title=undated_review_title)
            return status, evidence, 1
    except httpx.HTTPError:
        return fail("retry", "transport_retry", 1)
    except (UnicodeError, ValueError, TypeError, RecursionError):
        return fail("unavailable", "response_parse_unproven", 1)


def run_manual_breezy_review(
    *, database: Path, client_id: str, profile_id: str, posting_url: str,
    now: datetime | None = None, http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """One explicitly authorized exact observation, no inventory or Sheets."""
    result = {"mode": "manual_breezy_private_review", "status": "unavailable", "employer_requests": 0}
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    coordinates = approved_breezy_coordinates(posting_url)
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
            status, evidence, count = observe_exact_breezy_review(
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
            withdrawn=() if evidence is not None else ((f"breezy:{board}", post),),
            observed_at=observed_at,
        )
        visible = evidence is not None and any(
            item.provider == "breezy" and item.board == board and str(item.provider_posting_id) == post
            for item in private.read(as_of=observed_at)
        )
        result["status"] = "private_review_available" if visible else "held"
        return result
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        return result
