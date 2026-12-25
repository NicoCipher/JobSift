"""Exact Personio public SSR employer observation for uncertain Review only."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.models import Job, MatchDecision, RemoteStatus
from job_scout.exact_jobposting_page import _unique_pairs
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.operator_transport import transport_key
from job_scout.personio_identity import exact_personio_coordinates
from job_scout.review_evidence import PersonioReviewEvidence, _compact, _stable_brief_fingerprint
from job_scout.storage.factory import create_repository
from job_scout.teamtailor_private_review import _publication_timestamp, _TeamtailorPage
from job_scout.workable_private_review import _region_scope

PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS: frozenset[str] = frozenset()
_MAX_BYTES = 2_000_000


def approved_personio_coordinates(url: object) -> tuple[str, str] | None:
    coordinates = exact_personio_coordinates(url)
    if coordinates is None or coordinates[0] not in PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS:
        return None
    return coordinates


def known_personio_withdrawal(lead, brief) -> tuple[str, str] | None:
    """Trusted exact negative index evidence can only retract its own Review card."""
    scope = _region_scope(brief)
    if scope is None or scope[0] != lead.region or lead.source_platform != "personio":
        return None
    coordinates = approved_personio_coordinates(lead.private_review_url)
    index = lead.source_posting_evidence
    if (
        coordinates is None or index.get("source_platform") != "personio"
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
    return (f"personio:{coordinates[0]}", coordinates[1]) if negative else None


class _PersonioPage(_TeamtailorPage):
    """Parse data only; no JS execution, no private fields emitted or stored."""

    def __init__(self):
        super().__init__(capture_visibility=True)
        self.flight = []
        self._inline_script = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "script":
            attributes = dict(attrs)
            self._inline_script = not attributes.get("src") and not attributes.get("type")

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == "script":
            self._inline_script = False

    def handle_data(self, data):
        super().handle_data(data)
        if self._inline_script and data.startswith("self.__next_f.push("):
            if not data.endswith(")"):
                raise ValueError("malformed Personio SSR envelope")
            record = json.loads(data[len("self.__next_f.push("):-1], object_pairs_hook=_unique_pairs)
            if isinstance(record, list) and len(record) == 2 and record[0] == 1 and isinstance(record[1], str):
                self.flight.append(record[1].encode())


def _ssr_observation(chunks):
    """Read length-framed React Flight model records; never parse text records as evidence."""
    body = b"".join(chunks)
    if not body or len(body) > _MAX_BYTES:
        return None
    candidates = []
    seen = set()
    offset = 0
    while offset < len(body):
        match = re.match(rb"([0-9a-f]{0,8}):", body[offset:offset+10])
        if match is None:
            return None
        identifier = match[1]
        start = offset + match.end()
        text = re.match(rb"T([0-9a-f]{1,8}),", body[start:start+10])
        if text:
            offset = start + text.end() + int(text[1], 16)
            if offset > len(body):
                return None
            continue
        end = body.find(b"\n", start)
        if end < 0:
            return None
        payload = body[start:end]
        offset = end + 1
        if not payload.startswith((b"[", b"{")):
            continue  # Imported components and resource hints are not models.
        if not identifier or identifier in seen or len(seen) >= 4096:
            return None
        seen.add(identifier)
        parsed = json.loads(payload, object_pairs_hook=_unique_pairs)
        stack = [parsed]
        visited = 0
        while stack:
            item = stack.pop()
            visited += 1
            if visited > 50000:
                return None
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if isinstance(item.get("job"), dict) and "published_at" in item["job"]:
                    candidates.append(item)
                stack.extend(item.values())
    return candidates[0] if len(candidates) == 1 else None


def _decimal(value):
    token = str(value) if type(value) in (int, str) else ""
    return token if re.fullmatch(r"[1-9][0-9]{0,19}", token) else None


def _remote_country(detail, description):
    places = detail.get("jobLocation")
    if not isinstance(places, list):
        places = [places]
    codes = set()
    remote = set()
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if not isinstance(address, dict):
            return None
        code = address.get("addressCountry")
        if not isinstance(code, str) or not country_name(code):
            return None
        codes.add(code)
        if address.get("addressLocality") == "Remote":
            remote.add(code)
    if len(remote) != 1 or codes != remote:
        return None
    code = next(iter(remote))
    country = country_name(code)
    # The captured employer explicitly says work from home anywhere in Germany.
    # An office named Remote or generic hybrid/home days is insufficient.
    words = [country]
    if code == "DE":
        words.append("Deutschland")
    if code == "US":
        words.append("USA")
    names = "(?:" + "|".join(re.escape(name) for name in words) + ")"
    explicit = re.search(
        r"(?i)\b(?:work from home|work remotely|work remote|fully remote|100% remote)"
        r"\s+(?:from\s+)?(?:anywhere|throughout)\s+(?:in\s+)?(?:the\s+)?" + names + r"\b",
        description,
    )
    # Employer-localized copy can explicitly establish the same nationwide
    # remote scope. Recognize only the unambiguous German phrase, with the
    # existing structured location and SSR office corroboration unchanged.
    german_explicit = code == "DE" and re.search(
        r"(?i)\b(?:die\s+)?Vollzeit[- ]Anstellung\s+ist\s+(?:ab sofort,\s*)?"
        r"remote aus ganz Deutschland verfügbar(?:[.!]|$)", description,
    ) and not re.search(
        r"(?i)\b(?:hybrid|Präsenzpflicht|Büropflicht|vor Ort|Anwesenheitspflicht|Bürotage)\b"
        r"|\b(?:nicht|kein(?:e|en|er|es)?)\s+(?:vollständig\s+)?remote\b", description,
    )
    if (not explicit and not german_explicit) or re.search(
        r"(?i)\b(?:cannot|can't|must not|not permitted to|not allowed to|unable to|may not)"
        r"\s+(?:work from home|work remotely|work remote)\b", description,
    ):
        return None
    return code, country


def _typed_observation(page, *, board, post, url, brief, now, capture_publication=None, page_sha256=None, diagnostic=None):
    def fail(status, reason):
        if diagnostic is not None:
            diagnostic(reason)
        return status, None

    scope = _region_scope(brief)
    if scope is None or page.chunk is not None or len(page.jobs) != 1 or page.has_base:
        return fail("unavailable", "structured_posting_unproven")
    if len(page.canonical) != 1 or exact_personio_coordinates(page.canonical[0]) != (board, post):
        return fail("unavailable", "posting_identity_unproven")
    canonical = page.canonical[0]
    model = _ssr_observation(page.flight)
    if model is None or model.get("currentHost") != board or model.get("preview_id") not in (None, "$undefined"):
        return fail("unavailable", "ssr_identity_unproven")
    raw, settings = model["job"], model.get("careerSiteSettings")
    if not isinstance(settings, dict):
        return fail("unavailable", "ssr_identity_unproven")
    company_id = _decimal(settings.get("company_id"))
    detail = page.jobs[0]
    identifier, organization = detail.get("identifier"), detail.get("hiringOrganization")
    employer = organization.get("name") if isinstance(organization, dict) else None
    if (
        company_id is None or _decimal(raw.get("id")) != post
        or not isinstance(identifier, dict) or identifier.get("value") != f"{post}-{company_id}"
        or not isinstance(employer, str) or not employer.strip()
        or identifier.get("name") != employer or settings.get("company_name") != employer
        or detail.get("url") not in (None, canonical, url)
    ):
        return fail("unavailable", "posting_identity_unproven")
    title, description = detail.get("title"), detail.get("description")
    if not isinstance(title, str) or raw.get("name") != title or not title.strip() or not isinstance(description, str):
        return fail("unavailable", "role_content_unproven")
    published, created = (_publication_timestamp(raw.get(key)) for key in ("published_at", "created_at"))
    if published is None or created is None or not created <= published <= now:
        return fail("unavailable", "publication_time_unproven")
    # SSR supplies a strictly validated offset-bearing instant. The structured
    # date may be its UTC calendar day (existing contract) or its explicit
    # source-offset calendar day. Never infer another timezone or adjacent day.
    proof_published = published
    if detail.get("datePosted") != published.date().isoformat():
        source_published = datetime.fromisoformat(raw["published_at"])
        if detail.get("datePosted") != source_published.date().isoformat():
            return fail("unavailable", "publication_time_unproven")
        proof_published = source_published
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if now - published > max_age or (now - published == max_age and capture_publication is None):
        return fail("held", "stale_publication")
    deadline = None
    if detail.get("validThrough") is not None:
        deadline = _publication_timestamp(detail["validThrough"])
        if deadline is None:
            return fail("unavailable", "deadline_time_unproven")
        if deadline <= now:
            return fail("held", "expired_deadline")
    changed = None
    if raw.get("updated_at") is not None:
        changed = _publication_timestamp(raw["updated_at"])
        if changed is None or not created <= changed <= now:
            return fail("unavailable", "edit_time_unproven")
    links = [urljoin(url, href) for href in page.visible_links if "/apply" in href]
    if not links or any(
        exact_personio_coordinates(link, allow_application=True) != (board, post)
        or urlsplit(link).path != f"/job/{post}/apply" for link in links
    ):
        return fail("unavailable", "exact_application_route_unproven")
    description_text = html_to_text(description)
    geography = _remote_country(detail, description_text)
    if geography is None:
        return fail("unavailable", "remote_country_unproven")
    code, country = geography
    # SSR Remote office must corroborate the structured remote country.
    office = raw.get("main_office")
    if office not in {f"Remote ({country})", "Remote (Deutschland)" if code == "DE" else f"Remote ({country})"}:
        return fail("unavailable", "remote_office_unproven")
    region, allowed = scope
    if code not in allowed:
        return fail("held", "explicit_wrong_country")
    content_identity = hashlib.sha256(description_text.encode()).hexdigest()
    job = Job(
        id=f"personio-review:{board}:{post}", source="personio", source_job_id=post,
        source_board_id=board, title=title, company=employer, job_url=canonical,
        canonical_url=canonical, description_text=description_text, eligible_countries={country},
        remote_status=RemoteStatus.REMOTE, location_text=country, posted_at=published,
        discovered_at=now, last_seen_at=now, content_fingerprint=content_identity,
        raw_metadata={"review_only": True},
    )
    decision = match_job(job, brief).decision
    if decision is not MatchDecision.STRONG_MATCH:
        return fail("held", "explicit_match_rejected" if decision is MatchDecision.REJECT else "match_unproven")
    if (capture_publication is not None and page_sha256 and len(set(links)) == 1
            and detail.get("jobLocationType") in (None,"TELECOMMUTE")
            and (not page.published or len(page.published)==1 and _publication_timestamp(page.published[0])==published)
            and (not page.modified or len(page.modified)==1 and changed is not None and _publication_timestamp(page.modified[0])==changed)):
        fingerprint = hashlib.sha256(json.dumps([company_id, title, content_identity, country], separators=(",", ":")).encode()).hexdigest()
        capture_publication(Job.model_validate(job.model_dump() | {
            "apply_url": next(iter(set(links))), "description_html": description,
            "content_fingerprint": fingerprint,
            "raw_metadata": {"review_only": True, "board": board, "provider_posting_id": post,
                "company_id": company_id, "organization": employer, "remote_authority": "personio_ssr_corroborated_remote_country",
                "applicant_countries": [country], "content_identity": content_identity,
                "published_at": proof_published.isoformat(), "created_at": created.isoformat(),
                "structured_day": detail["datePosted"], "modified_at": changed.isoformat() if changed else None,
                "valid_through": deadline.isoformat() if deadline else None, "page_sha256": page_sha256},
        }))
    if now - published == max_age:
        return "review", None
    return "review", PersonioReviewEvidence(
        board=board, provider_posting_id=post, employer_company_id=company_id,
        canonical_url=canonical, title=_compact(title, 160), employer=_compact(employer, 160),
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=region, countries_matching_scope=(code,), observed_at=now,
        created_at=created, advertised_at=published,
        expires_at=min(now+timedelta(hours=6), published+max_age, deadline or now+timedelta(hours=6)),
        content_identity=content_identity,
    )


def observe_exact_personio_review(*, posting_url, brief, now, client, capture_publication=None, publication_boards=None, diagnostic=None):
    """One bounded read-only exact page, never follow redirects or apply."""
    def fail(status, reason, requests):
        if diagnostic is not None:
            diagnostic(reason)
        return status, None, requests

    coordinates = approved_personio_coordinates(posting_url) if publication_boards is None else exact_personio_coordinates(posting_url)
    if (coordinates is None or now.utcoffset() is None or _region_scope(brief) is None
            or publication_boards is not None and coordinates[0] not in publication_boards):
        return fail("unavailable", "scope_unproven", 0)
    try:
        request = httpx.Request("GET", posting_url, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            if response.history or str(response.url) != posting_url:
                return fail("unavailable", "response_identity_unproven", 1)
            if response.status_code in (404, 410):
                return fail("held", "exact_posting_gone" if response.status_code == 410 else "exact_posting_not_found", 1)
            if response.status_code in (403, 429) or response.status_code >= 500 or "retry-after" in response.headers:
                return fail("retry", "provider_retry", 1)
            lengths = response.headers.get_list("content-length")
            if (
                response.status_code != 200
                or response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/html"
                or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                or "content-range" in response.headers
                or lengths and (
                    len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                    or len(lengths[0]) > 8 or not 0 < int(lengths[0]) <= _MAX_BYTES
                    or "transfer-encoding" in response.headers
                )
            ):
                return fail("unavailable", "response_contract_unproven", 1)
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body)+len(chunk) > _MAX_BYTES:
                    return fail("unavailable", "response_body_unproven", 1)
                body.extend(chunk)
            if not body or lengths and len(body) != int(lengths[0]):
                return fail("unavailable", "response_body_unproven", 1)
            page = _PersonioPage()
            page.feed(body.decode("utf-8"))
            page.close()
            status, evidence = _typed_observation(
                page, board=coordinates[0], post=coordinates[1], url=posting_url, brief=brief, now=now,
                capture_publication=capture_publication, page_sha256=hashlib.sha256(body).hexdigest(), diagnostic=diagnostic,
            )
            return status, evidence, 1
        finally:
            response.close()
    except httpx.HTTPError:
        return fail("retry", "transport_retry", 1)
    except (UnicodeError, ValueError, TypeError, RecursionError):
        return fail("unavailable", "response_parse_unproven", 1)


def run_manual_personio_review(
    *, database: Path, client_id: str, profile_id: str, posting_url: str,
    now: datetime | None = None, http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """One explicitly authorized exact observation, no inventory or Sheets."""
    result = {"mode": "manual_personio_private_review", "status": "unavailable", "employer_requests": 0}
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    coordinates = approved_personio_coordinates(posting_url)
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
            status, evidence, count = observe_exact_personio_review(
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
            withdrawn=() if evidence is not None else ((f"personio:{board}", post),),
            observed_at=observed_at,
        )
        visible = evidence is not None and any(
            item.provider == "personio" and item.board == board and str(item.provider_posting_id) == post
            for item in private.read(as_of=observed_at)
        )
        result["status"] = "private_review_available" if visible else "held"
        return result
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        return result
