"""Explicit manual exact Workable observation for the private Review store only."""

from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.models import Job, MatchDecision, RemoteStatus, RuleIntent, SourceTarget
from job_scout.headcountlabs import (
    EUROPE_REGION_COUNTRIES,
    US_REGION_COUNTRIES,
    _countries_from_brief,
)
from job_scout.headcountlabs_verify import verify_exact_workable_detail
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import html_to_text
from job_scout.normalization.country_codes import country_name
from job_scout.operator_transport import transport_key
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from job_scout.review_evidence import (
    WorkableReviewEvidence,
    _compact,
    _stable_brief_fingerprint,
)
from job_scout.storage.factory import create_repository

_ROUTE = re.compile(
    r"https://apply\.workable\.com/([a-z0-9][a-z0-9-]{0,62})/j/([A-Z0-9]{8,24})(?:/apply)?/?"
)


def _aware_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _document_day(value: object) -> date | None:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    parsed = _aware_utc(value)
    return parsed.date() if parsed is not None else None


def _region_scope(brief):
    scope = set(_countries_from_brief(brief, ()))
    if (
        not scope or brief.target_market.intent is not RuleIntent.MUST
        or brief.work_mode.intent is not RuleIntent.MUST or brief.work_mode.modes != {RemoteStatus.REMOTE}
    ):
        return None
    if scope <= set(US_REGION_COUNTRIES):
        return "us", scope
    if scope <= set(EUROPE_REGION_COUNTRIES):
        return "eu", scope
    return None


def _typed_observation(job: Job, detail: dict[str, Any], brief, now: datetime) -> WorkableReviewEvidence | None:
    eligible_scope = _region_scope(brief)
    if (
        eligible_scope is None or job.remote_status is not RemoteStatus.REMOTE
        or not isinstance(detail.get("locations"), list)
        or not any(
            isinstance(text := detail.get(key), str) and html_to_text(text)
            for key in ("description", "requirements")
        )
    ):
        return None
    region, scope = eligible_scope
    observed = []
    for loc in detail.get("locations") or ():
        if not isinstance(loc, dict) or loc.get("hidden") is not False:
            continue
        code, label = loc.get("countryCode"), loc.get("country")
        from_code = country_name(code) if isinstance(code, str) else None
        from_label = country_name(label) if isinstance(label, str) else None
        if (code and not from_code) or (label and not from_label) or (
            from_code and from_label and from_code != from_label
        ):
            return None
        if from_code or from_label:
            observed.append(from_code or from_label)
    matched = tuple(sorted(code for code in scope if country_name(code) in observed))
    if not matched or len(matched) > 40 or match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return None
    advertised = _aware_utc(detail.get("published"))
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if advertised is None or not timedelta(0) <= now - advertised < max_age:
        return None
    # No guessed repost: a present but incompatible second timestamp is a
    # hold, even though compatible timestamps still do not prove originality.
    for field in ("created_at", "published_on"):
        raw = detail.get(field)
        instant = _aware_utc(raw)
        if raw is not None and (
            _document_day(raw) != advertised.date()
            or instant is not None and (instant > now or field == "created_at" and instant > advertised)
        ):
            return None
    return WorkableReviewEvidence(
        board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), title=_compact(job.title, 160),
        employer=f"Workable account: {job.source_board_id}",
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=region, countries_matching_scope=matched, observed_at=now,
        advertised_at=advertised, expires_at=min(now + timedelta(hours=6), advertised + max_age),
    )


def run_manual_workable_review(
    *, database: Path, client_id: str, profile_id: str, posting_url: str,
    now: datetime | None = None, http_client: httpx.Client | None = None,
) -> dict[str, object]:
    """Consent boundary: one exact request, existing storage, no inventory or Sheets."""
    result = {"mode": "manual_workable_private_review", "status": "unavailable", "employer_requests": 0}
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    route = _ROUTE.fullmatch(posting_url) if len(posting_url) <= 220 else None
    if (key is None or route is None or route[1] not in WORKABLE_ALLOWED_BOARDS
        or now is not None and now.utcoffset() is None):
        return result
    board, shortcode = route.groups()
    try:
        repo = create_repository(database, initialized_only=True)
        private = DeferredReviewStore(repo, profile_id=profile_id, key=key)
        brief = private.load_registered_brief(client_id)
        if _region_scope(brief) is None:
            return result
        target = SourceTarget(source="workable", board_id=board, company=f"Workable account: {board}", enabled=True)
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        exact: dict[str, Any] = {}
        own_client = http_client is None
        client = http_client or httpx.Client(timeout=httpx.Timeout(12.0))
        try:
            job, status, requests, _error = verify_exact_workable_detail(
                target, shortcode, posting_url, client, observed_at, capture_private_detail=exact.update,
            )
        finally:
            if own_client:
                client.close()
        result["employer_requests"] = requests
        if job is None and status != "closed_at_employer":
            # A transient failure is not an employer withdrawal.
            return result
        evidence = _typed_observation(job, exact, brief, observed_at) if job is not None else None
        added = private.stash(
            brief=brief, items=(evidence,) if evidence else (),
            withdrawn=() if evidence else ((f"workable:{board}", shortcode),),
            observed_at=observed_at,
        )
        result["review_links_added"] = added
        visible = evidence is not None and any(
            item.provider == "workable" and item.board == board and item.provider_posting_id == shortcode
            for item in private.read(as_of=observed_at)
        )
        result["status"] = "private_review_available" if visible else "held"
        return result
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        # The manual command may be recorded; never echo links, client/profile
        # data, provider payloads or database failures to its console.
        return result
