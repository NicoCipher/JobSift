"""Source-neutral employer detail transport for already resolved exact postings.

Employer facts stay separate from non-authoritative discovery origin.
This seam contains no index freshness, admission, Review, persistence or delivery policy. Its only caller remains the
existing Headcount verifier, which retains every existing gate and receipt field.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.collectors.lever import LeverCollector, _LeverJob
from job_scout.collectors.smartrecruiters import (
    SmartRecruitersCollector,
    _PostingDetails,
)
from job_scout.collectors.workday import WorkdayCollector, WorkdayPostingClosed
from job_scout.domain.models import Job, LeverTargetConfig, SourceTarget, WorkdayTargetConfig
from job_scout.greenhouse_request import GreenhouseAttemptDenied, greenhouse_request


@dataclass(frozen=True)
class ExactPostingRequest:
    """Coordinates already resolved and admitted by the calling discovery path."""

    ats_candidate: dict[str, Any]
    employer_name: str
    provider_posting_id: str | None
    external_path: str | None


MAX_AGE_HOURS = 72
CORE_DETAIL_PROVIDERS = frozenset({"greenhouse", "lever", "smartrecruiters", "workday"})


def source_target(lead: ExactPostingRequest) -> SourceTarget:
    assert lead.ats_candidate is not None
    source = str(lead.ats_candidate["source"])
    coords = lead.ats_candidate["coordinates"]
    company = lead.employer_name or str(lead.ats_candidate.get("company_hint") or source)
    if source in {"greenhouse", "ashby", "smartrecruiters", "workable"}:
        board_id = str(coords["board"])
        return SourceTarget(source=source, board_id=board_id, company=company, enabled=True)
    if source == "lever":
        return SourceTarget(
            source="lever",
            board_id=f"{coords['instance']}:{coords['site']}",
            company=company,
            enabled=True,
            lever=LeverTargetConfig.model_validate(coords),
        )
    if source == "workday":
        config = WorkdayTargetConfig.model_validate(coords)
        return SourceTarget(
            source="workday",
            board_id=config.board_id,
            company=company,
            enabled=True,
            config=dict(coords),
        )
    raise ValueError(f"unsupported ATS source: {source}")


def _verify_greenhouse(
    lead: ExactPostingRequest, target: SourceTarget, client: httpx.Client, *, now: datetime | None,
) -> tuple[Job | None, str, int, str | None]:
    if not lead.provider_posting_id or not lead.provider_posting_id.isdigit():
        return None, "deferred_missing_posting_id", 0, "Greenhouse URL lacks numeric posting ID"
    post_id = int(lead.provider_posting_id)
    if post_id < 1:
        return None, "deferred_missing_posting_id", 0, "Greenhouse posting ID must be positive"
    board = target.board_id.strip()
    url = f"{GreenhouseCollector.base_url}/{quote(board, safe='')}/jobs/{post_id}"
    try:
        response = greenhouse_request(
            "GET",
            url,
            {"follow_redirects": False},
            lambda: client.get(url, follow_redirects=False),
        )
    except GreenhouseAttemptDenied as exc:
        return None, "deferred_local_hold", 0, str(exc)
    except httpx.RequestError as exc:
        return None, "network_error", 1, type(exc).__name__

    if response.status_code in {404, 410}:
        return None, "closed_at_employer", 1, f"HTTP {response.status_code}"
    if response.status_code == 429:
        return None, "rate_limited", 1, "HTTP 429"
    if response.status_code != 200:
        return None, "provider_error", 1, f"HTTP {response.status_code}"
    try:
        payload = response.json()
        if not isinstance(payload, dict) or type(payload.get("id")) is not int or payload["id"] != post_id:
            return None, "malformed_response", 1, "Greenhouse detail ID mismatch"
        item = _GreenhouseJob.model_validate(payload)
        job = GreenhouseCollector(client)._normalize(item, target)
        # A deadline on this exact response can rule out acceptance. A
        # future or missing deadline proves neither acceptance nor freshness.
        if payload.get("application_deadline") is not None:
            deadline = GreenhouseCollector._detail_deadline(response, payload, board, post_id)
            observed = datetime.now(UTC) if now is None else now
            if deadline is None or observed.utcoffset() is None:
                return None, "malformed_response", 1, "Greenhouse application deadline unproven"
            if observed >= datetime.fromisoformat(deadline["deadline_utc"]):
                return None, "closed_at_employer", 1, "Greenhouse application deadline elapsed"
    except (ValueError, ValidationError) as exc:
        return None, "malformed_response", 1, str(exc)[:160]
    return job, "verified", 1, None


def _verify_lever(
    lead: ExactPostingRequest, target: SourceTarget, client: httpx.Client,
) -> tuple[Job | None, str, int, str | None]:
    # Documented public exact posting endpoint:
    # https://github.com/lever/postings-api#get-a-specific-job-posting
    if not lead.provider_posting_id or target.lever is None:
        return None, "deferred_missing_posting_id", 0, "Lever identity is incomplete"
    config = target.lever
    posting_id = lead.provider_posting_id
    url = f"{LeverCollector._base(config)}/{quote(posting_id, safe='')}"
    try:
        response = client.get(url, params={"mode": "json"}, follow_redirects=False)
    except httpx.RequestError as exc:
        return None, "network_error", 1, type(exc).__name__
    if response.status_code in {404, 410}:
        return None, "closed_at_employer", 1, f"HTTP {response.status_code}"
    if response.status_code == 429 or (response.status_code == 403 and "retry-after" in response.headers):
        return None, "rate_limited", 1, f"HTTP {response.status_code}"
    if response.status_code != 200:
        return None, "provider_error", 1, f"HTTP {response.status_code}"
    try:
        item = _LeverJob.model_validate(response.json())
        if item.id != posting_id:
            return None, "malformed_response", 1, "Lever posting ID mismatch"
        expected_host = "jobs.lever.co" if config.instance == "global" else "jobs.eu.lever.co"
        def exact(link):
            parts = urlsplit(str(link))
            path = parts.path.removesuffix("/")
            expected_path = f"/{config.site}/{posting_id}"
            return (
                parts.scheme == "https" and parts.netloc.casefold() == expected_host
                and not parts.fragment and path in (expected_path, expected_path + "/apply")
            )

        if not exact(item.hostedUrl):
            return None, "malformed_response", 1, "Lever posting URL mismatch"
        job = LeverCollector(client)._normalize(item, target, config)
        # The employer supplied an exact hosted vacancy; match native inventory
        # when its separately supplied apply URL contradicts that identity.
        # Never construct another route or retain a wrong/opaque application URL.
        if not exact(item.applyUrl):
            job = job.model_copy(update={"apply_url": None})
    except (ValueError, ValidationError) as exc:
        return None, "malformed_response", 1, str(exc)[:160]
    # createdAt is normalized only when the employer payload supplies a valid
    # value; an index timestamp can never replace it.
    return job, "verified", 1, None


def _verify_smartrecruiters(
    lead: ExactPostingRequest, target: SourceTarget, client: httpx.Client
) -> tuple[Job | None, str, int, str | None]:
    if not lead.provider_posting_id:
        return None, "deferred_missing_posting_id", 0, "SmartRecruiters URL lacks posting ID"
    board = target.board_id.strip()
    posting_id = lead.provider_posting_id.strip()
    url = f"{SmartRecruitersCollector.base_url}/{quote(board, safe='')}/postings/{quote(posting_id, safe='')}"
    try:
        response = client.get(url, follow_redirects=False)
    except httpx.RequestError as exc:
        return None, "network_error", 1, type(exc).__name__

    if response.status_code in {404, 410}:
        return None, "closed_at_employer", 1, f"HTTP {response.status_code}"
    if response.status_code == 429:
        return None, "rate_limited", 1, "HTTP 429"
    if response.status_code != 200:
        return None, "provider_error", 1, f"HTTP {response.status_code}"
    try:
        detail = _PostingDetails.model_validate(response.json())
        if detail.active is False:
            return None, "closed_at_employer", 1, "posting active=false"
        SmartRecruitersCollector._validate_requested_posting(detail, posting_id, board)
        job = SmartRecruitersCollector(client)._normalize(detail, target, board=board)
    except (ValueError, ValidationError) as exc:
        return None, "malformed_response", 1, str(exc)[:160]
    return job, "verified", 1, None


def _verify_workday(
    lead: ExactPostingRequest, target: SourceTarget, client: httpx.Client
) -> tuple[Job | None, str, int, str | None]:
    if not lead.external_path or not WorkdayCollector._valid_external_path(lead.external_path):
        return None, "deferred_missing_posting_id", 0, "Workday URL lacks valid /job/ external path"
    assert lead.ats_candidate is not None
    config = WorkdayTargetConfig.model_validate(lead.ats_candidate["coordinates"])
    url = f"{WorkdayCollector._base(config)}{lead.external_path}"
    try:
        response = client.get(url, follow_redirects=False)
    except httpx.RequestError as exc:
        return None, "network_error", 1, type(exc).__name__

    if response.status_code in {404, 410}:
        return None, "closed_at_employer", 1, f"HTTP {response.status_code}"
    if response.status_code == 429:
        return None, "rate_limited", 1, "HTTP 429"
    if response.status_code != 200:
        return None, "provider_error", 1, f"HTTP {response.status_code}"
    try:
        body = response.json()
        if not isinstance(body, dict):
            raise TypeError("Workday detail payload is not an object")
        job = WorkdayCollector(client)._normalize(body, target, config, lead.external_path)
    except WorkdayPostingClosed:
        return None, "closed_at_employer", 1, "posting posted=false"
    except (TypeError, ValueError, ValidationError) as exc:
        return None, "malformed_response", 1, str(exc)[:160]
    return job, "verified", 1, None


def fetch_exact_core_posting(
    lead: ExactPostingRequest, target: SourceTarget, client: httpx.Client, *, now: datetime | None = None,
) -> tuple[Job | None, str, int, str | None]:
    """Reuse the existing single-posting transports without index provenance.

    The caller must establish source identity, board admission, available
    request budget and freshness/eligibility after receiving employer facts.
    This function never interprets a discovery index's publication timestamps.
    """
    source = str(lead.ats_candidate["source"])
    if source == "greenhouse":
        return _verify_greenhouse(lead, target, client, now=now)
    if source == "lever":
        return _verify_lever(lead, target, client)
    if source == "smartrecruiters":
        return _verify_smartrecruiters(lead, target, client)
    if source == "workday":
        return _verify_workday(lead, target, client)
    raise ValueError(f"unsupported exact core ATS source: {source}")


@dataclass(frozen=True)
class DiscoveryOrigin:
    """Caller-validated identity and non-authoritative source evidence.

    This data is never used to choose the employer request or override its
    publication date, eligibility, application status or normalized identity.
    It is returned separately, not copied to job metadata by the core.
    """

    source: str
    record_id: str
    evidence: dict[str, Any]


@dataclass(frozen=True)
class ExactCoreObservation:
    """Exact employer detail observation, not a delivery/admission decision."""

    origin: DiscoveryOrigin
    job: Job | None
    status: str
    employer_requests: int
    error: str | None
    freshness_status: str | None


def freshness_status(job: Job, *, now: datetime, max_age_hours: int = MAX_AGE_HOURS) -> str:
    if job.posted_at is None or job.posted_at.tzinfo is None:
        return "unknown_posting_age"
    age = now.astimezone(UTC) - job.posted_at.astimezone(UTC)
    if age < timedelta(0):
        return "future_timestamp"
    if age > timedelta(hours=max_age_hours):
        return "stale_over_72h"
    return "fresh_72h"


def observe_exact_core_posting(
    request: ExactPostingRequest,
    *,
    origin: DiscoveryOrigin,
    client: httpx.Client,
    now: datetime,
) -> ExactCoreObservation:
    """Bind an exact employer request and observation to separate provenance.

    Existing source policy must authorize the coordinates and reserve the
    request before calling this function. Target is derived only from those
    coordinates, not supplied by the discovery evidence.
    """
    job, status, attempts, error = fetch_exact_core_posting(
        request, source_target(request), client, now=now,
    )
    return ExactCoreObservation(
        origin=origin, job=job, status=status, employer_requests=attempts,
        error=error, freshness_status=freshness_status(job, now=now) if job is not None else None,
    )
