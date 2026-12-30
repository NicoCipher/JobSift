"""Explicit, default-off, one exact Gem posting observation for existing private Review."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.models import Job, MatchDecision, RemoteStatus
from job_scout.gem_identity import _identity, _us_remote_label, exact_gem_coordinates
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.operator_transport import transport_key
from job_scout.review_evidence import GemReviewEvidence, _compact, _stable_brief_fingerprint
from job_scout.storage.factory import create_repository
from job_scout.workable_private_review import _aware_utc, _region_scope

# No Gem employer is authorized by this code change. A reviewed deployment
# must supply the exact board allowlist separately, never via a URL or env flag.
GEM_PRIVATE_REVIEW_ALLOWED_BOARDS: frozenset[str] = frozenset()
_ORIGIN = "https://api.gem.com/job_board/v0"
_MAX_BYTES = 2_000_000


def _unique_pairs(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("ambiguous Gem JSON")
        fields[key] = value
    return fields


def _typed_observation(detail, *, board, post, url, brief, now, return_job=False):
    scope = _region_scope(brief)
    if scope is None or scope[0] != "us" or "US" not in scope[1]:
        return None
    if _us_remote_label(detail) is None or detail.get("absolute_url") != url:
        return None
    title, description = detail.get("title"), detail.get("content")
    if not isinstance(title, str) or not title.strip() or not isinstance(description, str):
        return None
    description_text = html_to_text(description)
    if not description_text:
        return None
    advertised = _aware_utc(detail.get("first_published_at"))
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if advertised is None or not timedelta(0) <= now - advertised <= max_age:
        return None
    if not return_job and now - advertised == max_age:
        return None
    # A verified per-post first-publication policy permits an older draft.
    # Existing private Review remains conservative about old creation signals.
    created = _aware_utc(detail.get("created_at"))
    updated = _aware_utc(detail.get("updated_at"))
    if (
        created is None or created > advertised
        or (not return_job and created <= now - max_age)
        or updated is None or not advertised <= updated <= now
    ):
        return None
    job = Job(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"gem:{board}:{post}")), source="gem", source_job_id=post, source_board_id=board,
        title=title, company=f"Gem account: {board}", job_url=url, canonical_url=url, apply_url=url,
        description_text=description_text, description_html=description,
        eligible_countries={"United States"}, country="United States",
        remote_status=RemoteStatus.REMOTE, location_text="United States - Remote",
        posted_at=advertised, discovered_at=now, last_seen_at=now,
        content_fingerprint=hashlib.sha256(json.dumps(
            [title, description, detail["location"], detail["location_type"]],
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest(),
        raw_metadata={k: detail[k] for k in (
            "id", "internal_job_id", "requisition_id", "absolute_url", "location",
            "location_type", "first_published_at", "created_at", "updated_at",
        )} | {"review_only": True},
    )
    # This transient object only checks role/country/attendance. It is never
    # persisted or used as verified age evidence.
    if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return None
    if return_job and now - advertised == max_age:
        return None, job
    evidence = GemReviewEvidence(
        board=board, provider_posting_id=post, canonical_url=url,
        title=_compact(title, 160), employer=f"Gem account: {board}",
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region="us", countries_matching_scope=("US",), observed_at=now,
        advertised_at=advertised, expires_at=min(now + timedelta(hours=6), advertised + max_age),
    )
    return (evidence, job) if return_job else evidence


def approved_gem_coordinates(url: object) -> tuple[str, str] | None:
    identity = exact_gem_coordinates(url)
    if identity is None or identity[0] not in GEM_PRIVATE_REVIEW_ALLOWED_BOARDS:
        return None
    return identity


def known_gem_withdrawal(lead, brief) -> tuple[str, str] | None:
    """A positive index contradiction may retract private evidence, never verify a job."""
    scope = _region_scope(brief)
    if (
        scope is None or scope[0] != "us" or lead.region != "us"
        or lead.source_platform != "gem"
    ):
        return None
    coordinates = approved_gem_coordinates(lead.private_review_url)
    index = lead.source_posting_evidence
    if (
        coordinates is None or index.get("source_platform") != "gem"
        or index.get("source_posting_id") != coordinates[1]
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
        and bool(countries) and "US" not in countries
        or reason == "wrong_work_mode" and index.get("observed_work_arrangement") in (
            "hybrid", "onsite", "on_site",
        )
        or reason == "role_miss" and bool(lead.title.strip())
    )
    return (f"gem:{coordinates[0]}", coordinates[1]) if negative else None


def _observe_exact_gem_posting(*, posting_url, brief, now, client, authorized_boards, for_publication=False):
    """Shared exact observation, no storage or verified inventory side effects.

    Caller authenticates private scope. Return only bounded status, evidence,
    count; transient failures must not be mistaken for exact closure.
    """
    coordinates = exact_gem_coordinates(posting_url)
    scope = _region_scope(brief)
    if coordinates is None or coordinates[0] not in authorized_boards or now.utcoffset() is None or scope is None or scope[0] != "us":
        return "unavailable", None, 0, None
    board, post = coordinates
    endpoint = f"{_ORIGIN}/{board}/job_posts/{post}"
    try:
        with client.stream("GET", endpoint, follow_redirects=False) as response:
            if response.history or str(response.url) != endpoint:
                return "unavailable", None, 1, None
            if response.status_code == 410:
                return "held", None, 1, None
            if response.status_code == 429 or response.status_code >= 500:
                return "retry", None, 1, None
            if response.status_code != 200 or response.headers.get(
                "content-type", ""
            ).split(";")[0].strip().lower() != "application/json":
                return "unavailable", None, 1, None
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_BYTES:
                    return "unavailable", None, 1, None
            detail = json.loads(body, object_pairs_hook=_unique_pairs)
            if not isinstance(detail, dict):
                return "unavailable", None, 1, None
            identity = _identity(detail, board)
            if identity is None or identity[0] != post or detail.get("absolute_url") != posting_url:
                return "unavailable", None, 1, None
            observation = _typed_observation(
                detail, board=board, post=post, url=posting_url, brief=brief, now=now, return_job=for_publication,
            )
            if observation is None:
                return "held", None, 1, None
            if for_publication:
                evidence, job = observation
                return "review", evidence, 1, job
            return "review", observation, 1, None
    except httpx.HTTPError:
        return "retry", None, 1, None
    except (UnicodeError, ValueError, TypeError):
        return "unavailable", None, 1, None



def observe_exact_gem_review(*, posting_url, brief, now, client):
    status, evidence, count, _ = _observe_exact_gem_posting(
        posting_url=posting_url, brief=brief, now=now, client=client,
        authorized_boards=GEM_PRIVATE_REVIEW_ALLOWED_BOARDS,
    )
    return status, evidence, count


def run_manual_gem_review(
    *, database: Path, client_id: str, profile_id: str, posting_url: str,
    now: datetime | None = None, http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """One authorized exact GET; no inventory, board listing, retry or Sheet call."""
    result = {"mode": "manual_gem_private_review", "status": "unavailable", "employer_requests": 0}
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    coordinates = approved_gem_coordinates(posting_url)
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
            status, evidence, count = observe_exact_gem_review(
                posting_url=posting_url, brief=brief, now=observed_at, client=client,
            )
        finally:
            if own_client:
                client.close()
        result["employer_requests"] = count
        if status not in {"held", "review"}:
            return result
        added = private.stash(
            brief=brief, items=(evidence,) if evidence is not None else (),
            withdrawn=() if evidence is not None else ((f"gem:{board}", post),),
            observed_at=observed_at,
        )
        result["review_links_added"] = added
        visible = evidence is not None and any(
            item.provider == "gem" and item.board == board and item.provider_posting_id == post
            for item in private.read(as_of=observed_at)
        )
        result["status"] = "private_review_available" if visible else "held"
        return result
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        return result
