"""Single-posting official ATS verification and disposable Review routing for Headcount Labs leads.

Preserves each discovered job's exact official URL, employer, provider posting ID,
and discovery evidence. Fetches only the single official posting payload (zero
full-board refreshes) for ATS providers that expose a single-posting endpoint:
Greenhouse, SmartRecruiters, Workday, Lever, and Workable. Providers without a single-posting
endpoint (Ashby) are explicitly deferred rather than inventing proof or
refreshing entire boards.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from job_scout.application_proof import ApplicationProof, probe_application
from job_scout.ashby_board_review import (
    AshbyBoardReviewState,
    observe_ashby_board_review,
    stage_verified_ashby_publication,
    verify_ashby_publication,
)
from job_scout.collectors.workable import _BOARD as _WORKABLE_BOARD
from job_scout.collectors.workable import _CODE as _WORKABLE_CODE
from job_scout.collectors.workable import WorkableCollector
from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, DeferredReviewStore
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import (
    Job,
    JobMatch,
    SourceTarget,
)
from job_scout.europe_brief_policy import (
    EUROPE_CLIENT_ID,
    approved_europe_brief,
    explicit_europe_countries,
)
from job_scout.exact_core_posting import (
    CORE_DETAIL_PROVIDERS,
    MAX_AGE_HOURS,
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
    source_target,
)
from job_scout.exact_core_posting import freshness_status as _freshness_status
from job_scout.headcountlabs import (
    EUROPE_REGION_COUNTRIES,
    HEADCOUNTLABS_ATTRIBUTION,
    HEADCOUNTLABS_USER_AGENT,
    MONTHLY_RECORD_CAP,
    US_REGION_COUNTRIES,
    HeadcountLabsDiscovery,
    HeadcountLabsLead,
    HeadcountLabsStopError,
    _lead_resume_key,
    build_title_advanced,
    extract_headcountlabs_lead,
    load_us_brief,
    resolve_api_key,
)
from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
from job_scout.matching.matcher import match_job
from job_scout.private_delivery_evidence import (
    PrivateDeliveryEvidence,
    PrivateJobProjection,
    seal_private_delivery_evidence,
    utc_text,
)
from job_scout.normalization.country_codes import country_name
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.posting_freshness import AshbyPublicationProof
from job_scout.private_link_report import (
    PrivateLinkRow,
    PRIVATE_US_RECORD_CAP,
    PRIVATE_US_PREFILTER_KEYS,
    PRIVATE_US_DETAIL_KEYS,
    PRIVATE_US_FORM_KEYS,
    private_report_url_allowed,
    private_report_workflow_context,
    seal_private_link_report,
    validate_private_report_recipient,
)
from job_scout.review_evidence import (
    PrivateReviewHandoff,
    ReviewEvidence,
    _stable_brief_fingerprint,
    deferred_ashby_evidence,
    known_ashby_withdrawal,
)
from job_scout.search_brief import SearchBrief
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

SINGLE_POSTING_PROVIDERS = frozenset({"greenhouse", "smartrecruiters", "workday", "workable", "lever"})
DEFERRED_NO_SINGLE_POSTING_PROVIDERS = frozenset({"ashby"})
_USER_AGENT = "JobSift-HeadcountLabsVerify/1.0 (+https://github.com/NicoCipher/JobSift)"


@dataclass(frozen=True)
class LeadVerificationResult:
    """Outcome of verifying one exact Headcount Labs job lead at the official ATS."""

    headcountlabs_job_id: str
    region: str
    employer: str
    title: str
    source: str | None
    provider_posting_id: str | None
    official_url: str | None
    verification_status: str
    employer_requests: int
    freshness_status: str | None = None
    match_decision: str | None = None
    match_reasons: tuple[str, ...] = ()
    review_disposition: str | None = None
    error: str | None = None
    job: Job | None = None
    discovery_evidence: dict[str, Any] | None = None

    def public_summary(self) -> dict[str, Any]:
        """Sanitized job-level summary suitable for CI step summaries (no secrets)."""
        return {
            "headcountlabs_job_id": self.headcountlabs_job_id,
            "region": self.region,
            "employer": self.employer,
            "title": self.title,
            "source": self.source,
            "provider_posting_id": self.provider_posting_id,
            "verification_status": self.verification_status,
            "employer_requests": self.employer_requests,
            "freshness_status": self.freshness_status,
            "match_decision": self.match_decision,
            "match_reasons": list(self.match_reasons),
            "review_disposition": self.review_disposition,
            "error": self.error,
        }


def _exact_posting_request(lead: HeadcountLabsLead) -> ExactPostingRequest:
    assert lead.ats_candidate is not None
    return ExactPostingRequest(
        ats_candidate=lead.ats_candidate,
        employer_name=lead.employer_name,
        provider_posting_id=lead.provider_posting_id,
        external_path=lead.external_path,
    )


def _source_target(lead: HeadcountLabsLead) -> SourceTarget:
    return source_target(_exact_posting_request(lead))


def _verify_workable(
    lead: HeadcountLabsLead, target: SourceTarget, client: httpx.Client, now: datetime
) -> tuple[Job | None, str, int, str | None]:
    return verify_exact_workable_detail(
        target, lead.provider_posting_id, lead.discovered_url, client, now,
    )


def verify_exact_workable_detail(
    target: SourceTarget, shortcode: str | None, posting_url: str | None,
    client: httpx.Client, now: datetime, *,
    capture_private_detail: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Job | None, str, int, str | None]:
    if not shortcode:
        return None, "deferred_missing_posting_id", 0, "Workable URL lacks shortcode"
    board = target.board_id.strip()
    code = shortcode.strip()
    try:
        advertised = urlsplit(posting_url or "")
    except ValueError:
        return None, "deferred_exact_route_unproven", 0, "invalid Workable posting URL"
    route = f"/{board}/j/{code}"
    if (
        not _WORKABLE_BOARD.fullmatch(board) or board.endswith("-")
        or not _WORKABLE_CODE.fullmatch(code)
        or advertised.scheme != "https" or advertised.netloc.casefold() != "apply.workable.com"
        or advertised.fragment
        or advertised.path not in {route, route + "/", route + "/apply", route + "/apply/"}
    ):
        return None, "deferred_exact_route_unproven", 0, "unbound Workable board or shortcode"
    url = f"https://apply.workable.com/api/v2/accounts/{quote(board, safe='')}/jobs/{quote(code, safe='')}"
    try:
        response = client.get(url, follow_redirects=False)
    except httpx.RequestError as exc:
        return None, "network_error", 1, type(exc).__name__

    if response.status_code == 429 or (
        response.status_code != 200 and "retry-after" in response.headers
    ):
        return None, "rate_limited", 1, f"HTTP {response.status_code}"
    if response.status_code in {404, 410}:
        return None, "closed_at_employer", 1, f"HTTP {response.status_code}"
    if response.status_code != 200 or str(response.url) != url:
        return None, "provider_error", 1, f"HTTP {response.status_code}"
    try:
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("shortcode") != code:
            raise ValueError("Workable shortcode mismatch")
        if payload.get("isInternal") is True or payload.get("state") in (
            "archived", "confidential", "draft", "internal",
        ):
            return None, "closed_at_employer", 1, "Workable listing is not public"
        if payload.get("state") != "published" or payload.get("isInternal") is not False:
            raise ValueError("Workable public state unproven")
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Workable detail has no official title")
        # Without the board list row, Workable's corroborated publication rule keeps
        # posted_at=None rather than inventing an uncorroborated publication timestamp.
        job = WorkableCollector(client, clock=lambda: now)._normalize(
            target, board, code, title.strip(), {}, payload, None, now
        )
    except (ValueError, ValidationError) as exc:
        return None, "malformed_response", 1, str(exc)[:160]
    # The URL can be constructed, but that is not evidence the application
    # opens or accepts submissions. Keep this exact detail observation held.
    if capture_private_detail is not None:
        capture_private_detail(payload)
    return job.model_copy(update={
        "apply_url": None,
        "raw_metadata": {
            **job.raw_metadata, "review_only": True, "accepting_application_verified": False,
        },
    }), "verified", 1, None


def verify_single_posting(
    lead: HeadcountLabsLead,
    *,
    client: httpx.Client,
    now: datetime,
) -> LeadVerificationResult:
    """Verify exactly one Headcount Labs job lead directly at its official ATS."""
    evidence = dict(lead.source_posting_evidence)
    if lead.rejection_reason is not None or lead.ats_candidate is None:
        return LeadVerificationResult(
            headcountlabs_job_id=lead.job_id,
            region=lead.region,
            employer=lead.employer_name,
            title=lead.title,
            source=lead.source_platform or None,
            provider_posting_id=lead.provider_posting_id,
            official_url=lead.discovered_url,
            verification_status=lead.rejection_reason or "rejected_prefilter",
            employer_requests=0,
            review_disposition=f"rejected_{lead.rejection_reason or 'prefilter'}",
            discovery_evidence=evidence,
        )

    source = str(lead.ats_candidate["source"])
    if source in DEFERRED_NO_SINGLE_POSTING_PROVIDERS:
        return LeadVerificationResult(
            headcountlabs_job_id=lead.job_id,
            region=lead.region,
            employer=lead.employer_name,
            title=lead.title,
            source=source,
            provider_posting_id=lead.provider_posting_id,
            official_url=lead.discovered_url,
            verification_status="deferred_no_single_posting_api",
            employer_requests=0,
            review_disposition="deferred_no_single_posting_api",
            error=f"{source} collector exposes board-level endpoint only; refusing full-board refresh",
            discovery_evidence=evidence,
        )
    if source not in SINGLE_POSTING_PROVIDERS:
        return LeadVerificationResult(
            headcountlabs_job_id=lead.job_id,
            region=lead.region,
            employer=lead.employer_name,
            title=lead.title,
            source=source,
            provider_posting_id=lead.provider_posting_id,
            official_url=lead.discovered_url,
            verification_status="unsupported_source",
            employer_requests=0,
            review_disposition="deferred_unsupported_source",
            discovery_evidence=evidence,
        )

    if source in CORE_DETAIL_PROVIDERS:
        observed = observe_exact_core_posting(
            _exact_posting_request(lead),
            origin=DiscoveryOrigin("headcountlabs", lead.job_id, evidence),
            client=client, now=now,
        )
        job, status, reqs, err = observed.job, observed.status, observed.employer_requests, observed.error
        evidence = observed.origin.evidence
        freshness = observed.freshness_status
    else:
        job, status, reqs, err = _verify_workable(lead, _source_target(lead), client, now)
        freshness = _freshness_status(job, now=now) if job is not None else None

    if job is not None:
        # Preserve non-authoritative discovery provenance separately from official ATS facts.
        meta = dict(job.raw_metadata or {})
        meta["headcountlabs_discovery"] = evidence
        job = job.model_copy(update={"raw_metadata": meta})
        return LeadVerificationResult(
            headcountlabs_job_id=lead.job_id,
            region=lead.region,
            employer=job.company,
            title=job.title,
            source=source,
            provider_posting_id=job.source_job_id,
            official_url=job.canonical_url,
            verification_status=status,
            employer_requests=reqs,
            freshness_status=freshness,
            error=err,
            job=job,
            discovery_evidence=evidence,
        )

    disposition = (
        "rejected_closed"
        if status == "closed_at_employer"
        else f"deferred_{status}"
        if status.startswith("deferred_")
        else f"failed_{status}"
    )
    return LeadVerificationResult(
        headcountlabs_job_id=lead.job_id,
        region=lead.region,
        employer=lead.employer_name,
        title=lead.title,
        source=source,
        provider_posting_id=lead.provider_posting_id,
        official_url=lead.discovered_url,
        verification_status=status,
        employer_requests=reqs,
        review_disposition=disposition,
        error=err,
        discovery_evidence=evidence,
    )


# Include the provider's actual request coordinate, not just a requisition
# number: two Workday external paths can carry the same index-supplied ID.
_DirectRequestKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class _CoreDirectResult:
    job: Job | None
    verification_status: str
    employer_requests: int
    error: str | None


@dataclass(frozen=True)
class _DirectObservation:
    result: LeadVerificationResult | _CoreDirectResult
    observed_at: datetime


@dataclass
class DirectVerificationRunState:
    """Ephemeral state for one bounded discovery run, shared by all briefs.

    Only a successful normalized employer observation or authoritative
    terminal closure can be reused. Transient attempts still require retry
    by every affected page, without another request in the current run.
    """

    observations: dict[_DirectRequestKey, _DirectObservation] = field(default_factory=dict)
    attempted: set[_DirectRequestKey] = field(default_factory=set)
    retry_required: set[_DirectRequestKey] = field(default_factory=set)
    checked_briefs: set[tuple[_DirectRequestKey, str]] = field(default_factory=set)
    throttled_sources: set[str] = field(default_factory=set)
    accepted_identities: set[tuple[str, str, str]] = field(default_factory=set)


def _route_admitted_core(
    *, source, identity, candidate, provider_posting_id, external_path, approved_companies,
    direct, legacy_direct_seen, remaining_requests, counts, retry_lead_keys, lead_key,
    brief, brief_fingerprint, now, jobs, observe, origin_metadata=None,
):
    """One shared exact core observation/cache/matcher path; caller owns authorization."""
    if identity not in approved_companies:
        counts["deferred_unadmitted"] += 1
        return
    posting = provider_posting_id or external_path
    if not posting:
        counts["deferred_missing_posting_id"] += 1
        return
    key = (source, identity, posting)
    # Workday detail requests are keyed by external path, not the
    # advertised requisition number, which may repeat or be omitted.
    request_posting = external_path if source == "workday" else provider_posting_id
    if not request_posting:
        counts["deferred_missing_posting_id"] += 1
        return
    request_key = (
        source, identity, request_posting,
        json.dumps(candidate["coordinates"], sort_keys=True, separators=(",", ":")),
    )
    scoped_key = (request_key, brief_fingerprint)
    observation = direct.observations.get(request_key)
    if observation is None:
        if source in direct.throttled_sources or request_key in direct.retry_required:
            counts["retry_required"] += 1
            retry_lead_keys.add(lead_key)
            return
        if request_key in direct.attempted or (
            legacy_direct_seen is not None and key in legacy_direct_seen
        ):
            counts["duplicate_leads"] += 1
            return
        if remaining_requests is not None and remaining_requests - counts["employer_requests_sent"] <= 0:
            counts["retry_required"] += 1
            retry_lead_keys.add(lead_key)
            return
        direct.attempted.add(request_key)
        if legacy_direct_seen is not None:
            legacy_direct_seen.add(key)
        result = observe(approved_companies[identity])
        counts["employer_requests_sent"] += result.employer_requests
        if result.job is not None or result.verification_status == "closed_at_employer":
            observation = _DirectObservation(result=result, observed_at=now)
            direct.observations[request_key] = observation
    else:
        result = observation.result
    if scoped_key in direct.checked_briefs:
        counts["duplicate_leads"] += 1
        return
    direct.checked_briefs.add(scoped_key)
    if result.job is None:
        counts["deferred_or_closed"] += 1
        if result.verification_status in {"network_error", "rate_limited", "deferred_local_hold"} or (
            result.verification_status == "provider_error" and
            (result.error or "").startswith("HTTP 5")
        ):
            counts["retry_required"] += 1
            retry_lead_keys.add(lead_key)
            direct.retry_required.add(request_key)
        if result.verification_status == "rate_limited":
            direct.throttled_sources.add(source)
        return
    # Cached employer facts may cross a freshness boundary between
    # regions/pages; neither a second lookup nor index timestamps can
    # manufacture a new observation time.
    if _freshness_status(result.job, now=now) != "fresh_72h":
        counts["rejected_freshness"] += 1
        return
    job = result.job
    if match_job(job, brief).decision != "strong_match":
        counts["rejected_brief"] += 1
        return
    job_identity = (job.source, job.source_board_id, job.source_job_id)
    if job_identity in direct.accepted_identities:
        counts["duplicate_leads"] += 1
        return
    # The shared inventory receives the official observation only once,
    # even if multiple client briefs accept it.
    assert observation is not None
    direct.accepted_identities.add(job_identity)
    counts["verified_jobs"] += 1
    job = job.model_copy(update={
        "discovered_at": observation.observed_at,
        "last_seen_at": observation.observed_at,
    })
    if origin_metadata is not None:
        key_name, evidence = origin_metadata
        job = job.model_copy(update={"raw_metadata": {**(job.raw_metadata or {}), key_name: evidence}})
    jobs[job_identity] = job


def _commit_admitted_core_jobs(repository, jobs, counts):
    """Use the sole existing monotonic inventory writer for all index origins."""
    persisted = 0
    if jobs:
        # Use exactly the shared PostgreSQL/SQLite writer lock. Only inspect
        # timestamps for matching identities, never download stored descriptions.
        predicates = " OR ".join("(source=? AND source_board_id=? AND source_job_id=?)" for _ in jobs)
        parameters = tuple(value for identity in jobs for value in identity)
        with repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT source,source_board_id,source_job_id,last_seen_at,last_verified_at "
                "FROM jobs WHERE " + predicates, parameters,
            ).fetchall()
            for row in rows:
                identity = (row["source"], row["source_board_id"], row["source_job_id"])
                try:
                    # A later board observation or closure outranks this earlier
                    # direct observation. Equal-time verification is held too.
                    later = max(
                        datetime.fromisoformat(row["last_seen_at"]),
                        datetime.fromisoformat(row["last_verified_at"]),
                    )
                    if later >= jobs[identity].last_seen_at:
                        jobs.pop(identity, None)
                        counts["held_newer_observation"] += 1
                except (ValueError, TypeError):
                    jobs.pop(identity, None)
                    counts["held_newer_observation"] += 1
            if jobs:
                repository._upsert_jobs_in_connection(
                    connection, jobs.values(), datetime.now(UTC).isoformat(),
                )
                persisted = len(jobs)
    return persisted


def persist_admitted_free_index_core_leads(
    leads, *, repository, brief, now, client, approved_companies,
    direct_verification_state, remaining_requests, expected_source, enabled=False,
):
    """Local source-neutral four-core rehearsal; no production caller or issuer.

    Caller supplies the already scoped admitted board snapshot, prior source
    reservation and remaining shared employer allowance. No source index
    request, optional ATS proof, or separate delivery path is created here.
    """
    from job_scout.free_job_indexes import FreeIndexLead, _classify_official_url, _fixture_client
    from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
    from job_scout.storage.sqlite import SQLiteRepository
    from job_scout.workable_private_review import _region_scope

    if (enabled is not True or type(expected_source) is not str or expected_source not in {"yubhub", "pegel"}
            or type(repository) is not SQLiteRepository or repository.remote_url
            or not _fixture_client(client) or client.is_closed or client.follow_redirects
            or type(direct_verification_state) is not DirectVerificationRunState
            or type(remaining_requests) is not int or not 0 <= remaining_requests <= MAX_RUN_REQUESTS
            or type(approved_companies) is not dict
            or any(type(k) is not str or type(v) is not str or not v.strip()
                   for k, v in approved_companies.items())
            or type(now) is not datetime or now.utcoffset() is None
            or type(brief) is not SearchBrief
            or type(leads) not in (list, tuple)
            or any(type(lead) is not FreeIndexLead for lead in leads)):
        return {"verified_jobs": 0, "employer_requests_sent": 0, "persisted_jobs": 0,
                "authority_held": 1}
    scope = _region_scope(brief)
    if scope is None or (scope[0] == "eu" and not approved_europe_brief(brief)):
        return {"verified_jobs": 0, "employer_requests_sent": 0, "persisted_jobs": 0,
                "authority_held": 1}
    region = "us" if scope[0] == "us" else "europe"
    counts: Counter[str] = Counter()
    retry_keys: set[str] = set()
    jobs: dict[tuple[str, str, str], Job] = {}
    for lead in leads:
        # Response cookies or any other changed client boundary must not
        # reach a later synthetic employer request, even on the same host.
        if not _fixture_client(client) or client.is_closed or client.follow_redirects:
            counts["authority_held"] += 1
            break
        if (lead.origin_source != expected_source or lead.region != region
                or lead.status != "ready_for_verification"
                or type(lead.record_id) is not str or not lead.record_id or lead.record_id == "missing"
                or type(lead.discovery_evidence) is not dict
                or lead.discovery_evidence.get("index_source") != expected_source
                or lead.discovery_evidence.get("authoritative_publication_date") is not False):
            counts["source_evidence_held"] += 1
            continue
        url, candidate, posting, external, status = _classify_official_url(lead.official_url)
        if (status != "ready_for_verification" or candidate is None or url != lead.official_url
                or candidate != lead.ats_candidate or posting != lead.provider_posting_id
                or external != lead.external_path or candidate["source"] not in CORE_DETAIL_PROVIDERS):
            counts["source_evidence_held"] += 1
            continue
        evidence = {**lead.discovery_evidence, "index_record_id": lead.record_id}
        # The source identity remains distinct from the exact ATS coordinate.
        origin = DiscoveryOrigin(expected_source, lead.record_id, evidence)

        def observe(employer, candidate=candidate, posting=posting, external=external, origin=origin):
            observed = observe_exact_core_posting(
                ExactPostingRequest(candidate, employer, posting, external),
                origin=origin, client=client, now=now,
            )
            job = observed.job
            if job is not None:
                job = job.model_copy(update={"raw_metadata": {
                    **(job.raw_metadata or {}), "free_index_discovery": observed.origin.evidence,
                }})
            return _CoreDirectResult(job, observed.status, observed.employer_requests, observed.error)

        _route_admitted_core(
            source=candidate["source"], identity=candidate["target_identity"], candidate=candidate,
            provider_posting_id=posting, external_path=external, approved_companies=approved_companies,
            direct=direct_verification_state, legacy_direct_seen=None, remaining_requests=remaining_requests,
            counts=counts, retry_lead_keys=retry_keys,
            lead_key=json.dumps((expected_source, lead.record_id, region), separators=(",", ":")),
            brief=brief, brief_fingerprint=_stable_brief_fingerprint(brief), now=now, jobs=jobs,
            observe=observe, origin_metadata=("free_index_discovery", evidence),
        )
    persisted = _commit_admitted_core_jobs(repository, jobs, counts)
    return {**dict(counts), "verified_jobs": counts["verified_jobs"],
            "employer_requests_sent": counts["employer_requests_sent"], "persisted_jobs": persisted}


def persist_admitted_verified_leads(
    leads: Sequence[HeadcountLabsLead],
    *,
    repository: Any,
    brief: SearchBrief | None,
    now: datetime,
    client: httpx.Client,
    approved_companies: dict[str, str],
    seen_postings: set[tuple[str, str, str]] | None = None,
    direct_verification_state: DirectVerificationRunState | None = None,
    private_review_throttled_sources: set[str] | None = None,
    private_review_handoff: PrivateReviewHandoff | None = None,
    deferred_review_store: DeferredReviewStore | None = None,
    ashby_review_state: AshbyBoardReviewState | None = None,
    ashby_remaining_requests: int = 0,
    resume_pending: frozenset[str] | None = None,
    track_retry_leads: bool = False,
    teamtailor_preparation=None,
    core_remaining_requests: int | None = None,
) -> dict[str, Any]:
    """Feed exact, fresh, eligible jobs on authorized boards into shared inventory.

    Unadmitted employers still use the existing health-gated board fallback.
    Never create a separate review batch, destination or writer here.
    Share direct_verification_state across pages/briefs in one run; scope
    seen_postings separately per private Review registration.
    """
    # The ordinary core route needs its own explicit physical GET ceiling,
    # independent of whether an optional scoped board adapter is enabled.
    # Absent a new ceiling, preserve the legacy caller's existing behavior.
    if core_remaining_requests is not None and (
        type(core_remaining_requests) is not int or core_remaining_requests < 0
    ):
        raise ValueError("invalid core employer request allowance")
    core_limit = core_remaining_requests
    if teamtailor_preparation is not None:
        core_limit = ashby_remaining_requests if core_limit is None else min(core_limit, ashby_remaining_requests)
    private_fixture = bool(getattr(teamtailor_preparation, "private_fixture_active", False))
    if private_fixture and (
        repository is not teamtailor_preparation.repository
        or deferred_review_store is not teamtailor_preparation.store
        or not teamtailor_preparation.fixture_transport_allowed(client)
    ):
        return {"verified_jobs": 0, "employer_requests_sent": 0}
    counts: Counter[str] = Counter()
    retry_lead_keys: set[str] = set()
    jobs: dict[tuple[str, str, str], Job] = {}
    seen: set[tuple[str, str, str]] = seen_postings if seen_postings is not None else set()
    direct = direct_verification_state or DirectVerificationRunState()
    # Older callers without a run state retain the existing shared seen-set
    # behavior. Normal discovery uses the explicit scoped/cached state.
    legacy_direct_seen = seen_postings if direct_verification_state is None else None
    private_throttled = private_review_throttled_sources if private_review_throttled_sources is not None else set()
    if brief is None:
        return {"verified_jobs": 0, "employer_requests_sent": 0}
    brief_fingerprint = _stable_brief_fingerprint(brief)
    pending_review: dict[tuple[str, str], ReviewEvidence] = {}
    review_requested = private_review_handoff is not None or deferred_review_store is not None
    withdrawals = ({identity for lead in leads if (identity := known_ashby_withdrawal(lead, brief))}
                   if deferred_review_store is not None and not private_fixture else set())
    review_rejected_index_ids = (
        {lead.job_id for lead in leads if lead.rejection_reason}
        if review_requested else set()
    )
    contradicted_review_postings = (
        {
            str(lead.source_posting_evidence.get("source_posting_id") or "")
            for lead in leads if lead.source_platform == "ashby"
            and lead.rejection_reason in {
                "closed_application", "posting_not_listed", "not_current", "stale_index_record",
                "wrong_region", "wrong_work_mode",
            }
        }
        if review_requested else set()
    )
    # Explicitly scoped private providers share registration, exact request
    # dedupe, throttle and withdrawal handling; neither enters the board queue.
    from job_scout.breezy_private_review import (
        approved_breezy_coordinates,
        known_breezy_withdrawal,
        observe_exact_breezy_review,
    )
    from job_scout.gem_private_review import (
        approved_gem_coordinates,
        known_gem_withdrawal,
        observe_exact_gem_review,
    )
    from job_scout.personio_private_review import (
        approved_personio_coordinates,
        known_personio_withdrawal,
        observe_exact_personio_review,
    )
    from job_scout.pinpoint_private_review import (
        approved_pinpoint_coordinates,
        known_pinpoint_withdrawal,
        observe_exact_pinpoint_review,
    )
    from job_scout.teamtailor_private_review import (
        approved_teamtailor_coordinates,
        known_teamtailor_withdrawal,
        observe_exact_teamtailor_review,
    )
    from job_scout.workable_private_review import (
        _region_scope,
        approved_scoped_workable_coordinates,
        known_workable_withdrawal,
        observe_exact_workable_review,
    )

    private_providers = {
        "gem": (approved_gem_coordinates, known_gem_withdrawal, observe_exact_gem_review, {"us"}),
        "workable": (
            approved_scoped_workable_coordinates, known_workable_withdrawal, observe_exact_workable_review,
            {"us", "eu"},
        ),
        "pinpoint": (
            approved_pinpoint_coordinates, known_pinpoint_withdrawal, observe_exact_pinpoint_review,
            {"us", "eu"},
        ),
        "teamtailor": (
            approved_teamtailor_coordinates, known_teamtailor_withdrawal, observe_exact_teamtailor_review,
            {"us", "eu"},
        ),
        "personio": (
            approved_personio_coordinates, known_personio_withdrawal, observe_exact_personio_review,
            {"us", "eu"},
        ),
        "breezy": (
            approved_breezy_coordinates, known_breezy_withdrawal, observe_exact_breezy_review,
            {"us", "eu"},
        ),
    }
    if teamtailor_preparation is not None and "recruitee" in teamtailor_preparation.providers:
        from job_scout.recruitee_identity import exact_recruitee_coordinates, numeric_id

        private_providers["recruitee"] = (
            exact_recruitee_coordinates, lambda *_: None, None, {"us", "eu"},
        )
    scope = _region_scope(brief)
    review_authorized = None
    contradictions = {
        lead.job_id for lead in leads if lead.rejection_reason and not (
            lead.source_platform in private_providers and lead.rejection_reason == "unsupported_source"
            and lead.private_review_url and lead.provider_posting_id
        )
    }
    negative_reasons = {
        "closed_application", "posting_not_listed", "not_current", "stale_index_record",
        "wrong_region", "wrong_work_mode", "role_miss",
    }
    negative_urls = {
        (lead.source_platform, lead.private_review_url) for lead in leads
        if lead.source_platform in private_providers and lead.rejection_reason in negative_reasons
        and lead.private_review_url
    }

    def authorize_exact_review_store():
        nonlocal review_authorized
        if review_authorized is None:
            try:
                authorized = deferred_review_store.load_registered_brief(brief.client_id)
                review_authorized = _stable_brief_fingerprint(authorized) == brief_fingerprint
            except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
                review_authorized = False
            if not review_authorized:
                counts["private_deferred_review_unavailable"] += 1
        return review_authorized

    if private_fixture:
        # New private fixture scopes cannot use a static public allowlist's
        # withdrawal helpers. Hold contradictory exact coordinates for both
        # discovery directions, without retracting unrelated existing cards.
        for lead in leads:
            if lead.rejection_reason in negative_reasons and scope is not None and scope[0] == lead.region:
                teamtailor_preparation.hold_private_fixture_coordinate(
                    lead.source_platform, lead.private_review_url, brief=brief, client=client,
                )
    if deferred_review_store is not None and negative_urls and not private_fixture:
        exact_negatives = {
            identity for lead in leads if lead.source_platform in private_providers
            and (identity := private_providers[lead.source_platform][1](lead, brief)) is not None
        }
        if exact_negatives and authorize_exact_review_store():
            withdrawals.update(exact_negatives)

    for lead in leads:
        lead_key = _lead_resume_key(lead) if track_retry_leads else ""
        if resume_pending is not None and lead_key not in resume_pending:
            continue
        provider = lead.source_platform
        if private_fixture and provider not in teamtailor_preparation.providers:
            continue
        if (
            deferred_review_store is not None and provider in private_providers
            and (
                provider != "workable" and lead.rejection_reason == "unsupported_source" and lead.ats_candidate is None
                or provider == "workable" and lead.rejection_reason is None and lead.ats_candidate is not None
            )
            and scope is not None and scope[0] == lead.region
            and lead.region in private_providers[provider][3]
            and lead.private_review_url and lead.job_id and lead.job_id not in contradictions
            and (provider, lead.private_review_url) not in negative_urls
        ):
            approved, _, observe, _ = private_providers[provider]
            coordinates = approved(lead.private_review_url)
            if coordinates is None and private_fixture:
                coordinates = teamtailor_preparation.private_coordinates(
                    provider, lead.private_review_url, brief=brief, client=client,
                )
            if private_fixture and (
                coordinates is None or not teamtailor_preparation.includes(provider, coordinates[0])
            ):
                continue
            index = lead.source_posting_evidence
            check = index.get("latest_application_check")
            outcome = check.get("result") if isinstance(check, dict) else None
            countries = index.get("observed_country_codes")
            if (
                coordinates is None
                or (provider != "recruitee" and (
                    coordinates[1] != lead.provider_posting_id
                    or index.get("source_posting_id") not in (None, coordinates[1])
                ))
                or (provider == "recruitee" and (
                    not teamtailor_preparation.includes(provider, coordinates[0])
                    or numeric_id(index.get("source_posting_id")) is None
                    or numeric_id(index.get("source_posting_id")) != lead.provider_posting_id
                ))
                or index.get("source_platform") != provider or index.get("posting_status") != "listed"
                or (provider in {"pinpoint", "teamtailor", "breezy", "workable", "personio"}
                    and index.get("source_posting_id") != coordinates[1])
                or (provider == "workable" and (
                    lead.ats_candidate.get("source") != "workable"
                    or lead.ats_candidate.get("target_identity") != f"workable:{coordinates[0]}"
                    or lead.ats_candidate.get("coordinates") != {"board": coordinates[0]}
                ))
                or index.get("observed_work_arrangement") != "remote"
                or not isinstance(countries, (tuple, list))
                or not all(isinstance(code, str) for code in countries) or not (scope[1] & set(countries))
                or outcome not in (None, "available", "unknown", "unchecked")
            ):
                continue
            if not authorize_exact_review_store():
                continue
            board, posting = coordinates
            identity = f"{provider}:{board}"
            if (identity, posting) in withdrawals:
                continue
            key = (provider, identity, posting)
            if key in seen:
                counts["duplicate_leads"] += 1
                continue
            if provider in private_throttled:
                counts["retry_required"] += 1
                retry_lead_keys.add(lead_key)
                continue
            if (teamtailor_preparation is not None or provider == "personio") and (
                ashby_remaining_requests - counts["employer_requests_sent"] <= 0
            ):
                counts["retry_required"] += 1
                retry_lead_keys.add(lead_key)
                continue
            if (
                teamtailor_preparation is not None and teamtailor_preparation.includes(provider, board)
            ):
                status, evidence, requests, retry = teamtailor_preparation.verify(
                    lead, brief, now=now, client=client, lead_key=lead_key,
                    remaining_requests=ashby_remaining_requests - counts["employer_requests_sent"],
                )
                counts["employer_requests_sent"] += requests
                if requests:
                    seen.add(key)
                if retry:
                    counts["retry_required"] += 1
                    retry_lead_keys.add(lead_key)
                if status in {"employer_publication_verified", "employer_calendar_publication_verified"}:
                    counts[f"{provider}_publication_verified"] += 1
                    counts["verified_jobs"] += 1
                elif status in {"retry", "form_rate_limited", "form_request_held"}:
                    private_throttled.add(provider)
                elif provider != "recruitee" and status in {"held", "form_closed_signal", "known_edit_or_contradiction"}:
                    withdrawals.add((identity, posting))
                elif not private_fixture and evidence is not None and len(pending_review) < 60:
                    pending_review.setdefault((identity, posting), evidence)
                continue
            if observe is None or private_fixture:  # No ordinary private Review observer under a fixture witness.
                continue
            seen.add(key)
            status, evidence, requests = observe(
                posting_url=lead.private_review_url, brief=brief, now=now, client=client,
            )
            counts["employer_requests_sent"] += requests
            if status == "retry":
                counts["retry_required"] += 1
                retry_lead_keys.add(lead_key)
                private_throttled.add(provider)
            elif status == "review" and evidence is not None:
                if len(pending_review) < 60:
                    pending_review.setdefault((identity, posting), evidence)
            elif status == "held":
                withdrawals.add((identity, posting))
            continue
        if private_fixture:
            continue  # No ordinary index/provider fallback under fixture-only authority.
        if lead.rejection_reason or not lead.ats_candidate:
            continue
        candidate = lead.ats_candidate
        identity = str(candidate["target_identity"])
        source = str(candidate["source"])
        # Workable's canary has a separate activation and publication fence.
        if source not in SINGLE_POSTING_PROVIDERS - {"workable"}:
            counts["deferred_provider"] += 1
            if (review_requested and source == "ashby"
                and identity in approved_companies and lead.job_id
                and lead.job_id not in review_rejected_index_ids
                and lead.provider_posting_id not in contradicted_review_postings):
                if ashby_review_state is not None:
                    if deferred_review_store is not None and not authorize_exact_review_store():
                        continue
                    board = identity.removeprefix("ashby:")
                    posting = lead.provider_posting_id
                    if not posting or (board, posting) in withdrawals:
                        continue
                    if teamtailor_preparation is not None and teamtailor_preparation.includes("ashby", board):
                        key = ("ashby", identity, posting)
                        if key in seen:
                            counts["duplicate_leads"] += 1
                            continue
                        status, review, requests, retry = teamtailor_preparation.verify(
                            lead, brief, now=now, client=client, lead_key=lead_key,
                            remaining_requests=ashby_remaining_requests - counts["employer_requests_sent"],
                            ashby_state=ashby_review_state,
                            ashby_employer=approved_companies[identity] or f"Ashby account: {board}",
                        )
                        counts["employer_requests_sent"] += requests
                        counts[f"ashby_review_{status}"] += 1
                        if requests or not retry or status == "employer_publication_verified":
                            seen.add(key)
                        if retry:
                            counts["retry_required"] += 1
                            retry_lead_keys.add(lead_key)
                        if status == "employer_publication_verified":
                            counts["ashby_publication_verified"] += 1
                            counts["verified_jobs"] += 1
                        elif status in {
                            "rejected_unlisted", "rejected_freshness", "rejected_brief",
                            "form_closed_signal", "known_edit_or_contradiction",
                        }:
                            withdrawals.add((board, posting))
                        elif review is not None and len(pending_review) < 60:
                            pending_review.setdefault((board, posting), review)
                        continue
                    status, review, requests = observe_ashby_board_review(
                        lead, brief, employer=approved_companies[identity] or f"Ashby account: {board}",
                        now=now, client=client, state=ashby_review_state,
                        remaining_requests=ashby_remaining_requests - counts["employer_requests_sent"],
                    )
                    counts["employer_requests_sent"] += requests
                    if review is not None:
                        scoped_review = (brief_fingerprint, review.board, str(review.provider_posting_id))
                        if scoped_review in ashby_review_state.reviewed_scopes:
                            status, review = "duplicate_review", None
                        else:
                            ashby_review_state.reviewed_scopes.add(scoped_review)
                    counts[f"ashby_review_{status}"] += 1
                    if status in {"rate_limited", "network_error", "deferred_provider_throttled"} or (
                        track_retry_leads and status == "deferred_request_budget"
                    ):
                        counts["retry_required"] += 1
                        retry_lead_keys.add(lead_key)
                    if status in {"rejected_unlisted", "rejected_freshness", "rejected_brief"}:
                        withdrawals.add((board, posting))
                    # Never fall back to index-only evidence after an explicit
                    # employer check was inconclusive or contradictory.
                else:
                    review = deferred_ashby_evidence(lead, brief, observed_at=now)
                if review is not None:
                    review_key = (review.board, str(review.provider_posting_id))
                    if len(pending_review) < 60:
                        pending_review.setdefault(review_key, review)
            continue
        _route_admitted_core(
            source=source, identity=identity, candidate=candidate,
            provider_posting_id=lead.provider_posting_id, external_path=lead.external_path,
            approved_companies=approved_companies, direct=direct, legacy_direct_seen=legacy_direct_seen,
            remaining_requests=core_limit,
            counts=counts, retry_lead_keys=retry_lead_keys, lead_key=lead_key,
            brief=brief, brief_fingerprint=brief_fingerprint, now=now, jobs=jobs,
            observe=lambda employer, lead=lead: verify_single_posting(
                replace(lead, employer_name=employer or lead.employer_name), client=client, now=now,
            ),
        )

    handoff_items = {key: value for key, value in pending_review.items() if value.provider == "ashby"}
    if private_review_handoff is not None and handoff_items:
        # Explicit private consumers only: suppress an already observed catalog
        # closure using one bounded identity read, with no descriptions.
        predicates = " OR ".join("(source_board_id=? AND source_job_id=?)" for _ in handoff_items)
        parameters = tuple(value for identity in handoff_items for value in identity)
        with repository.connect() as connection:
            closed = {
                (row["source_board_id"], row["source_job_id"])
                for row in connection.execute(
                    "SELECT source_board_id,source_job_id FROM jobs "
                    "WHERE source='ashby' AND lifecycle IN ('closed','possibly_closed') "
                    "AND (" + predicates + ")", parameters,
                ).fetchall()
            }
        for identity, review in handoff_items.items():
            if identity in closed:
                counts["private_review_catalog_holds"] += 1
                continue
            private_review_handoff.deliver(review)
            counts["private_review_handoffs"] += 1

    if deferred_review_store is not None and (pending_review or withdrawals):
        try:
            counts["private_deferred_review_stored"] += deferred_review_store.stash(
                brief=brief, items=tuple(pending_review.values()), withdrawn=withdrawals, observed_at=now,
            )
        except PRIVATE_REVIEW_ERRORS:
            # This optional Review failure must not affect verified inventory
            # or put private backend exception text in the discovery report.
            counts["private_deferred_review_unavailable"] += 1
            if track_retry_leads:
                # Storage did not commit. All attempted page leads must be
                # replayed (including withdrawals); no terminal proof cached.
                retry_lead_keys.update(_lead_resume_key(lead) for lead in leads)
                counts["retry_required"] += 1

    persisted = _commit_admitted_core_jobs(repository, jobs, counts)
    return {
        **dict(counts),
        "verified_jobs": counts["verified_jobs"],
        "employer_requests_sent": counts["employer_requests_sent"],
        "persisted_jobs": persisted + sum(counts[f"{provider}_publication_verified"] for provider in ("teamtailor", "pinpoint", "gem", "recruitee", "ashby", "personio", "breezy", "workable")),
        **({"_retry_lead_keys": sorted(retry_lead_keys)} if track_retry_leads else {}),
    }


def _private_board(provider: str, value: str) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,511}", value):
        return None
    return value.casefold() if provider in {"greenhouse", "smartrecruiters", "workable"} else value


def _private_posting(provider: str, value: str | None) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value):
        return None
    if provider == "greenhouse":
        return str(int(value)) if value.isascii() and value.isdigit() and int(value) > 0 else None
    if provider == "smartrecruiters":
        return value if value.isascii() and value.isdigit() else None
    if provider == "lever":
        return value.casefold() if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value) else None
    if provider == "workable":
        return value if _WORKABLE_CODE.fullmatch(value) else None
    return value


@dataclass(frozen=True)
class _PrivateNegativeScope:
    """Report-only suppression; uncertainty broadens the hold, never proof."""

    provider: str | None
    board: str | None = field(default=None, repr=False)
    posting: str | None = field(default=None, repr=False)

    def matches(self, candidate: _PrivateSelectedCandidate) -> bool:
        return (self.provider is None or self.provider == candidate.provider and (
            self.board is None or candidate.board is None or self.board == candidate.board and (
                self.posting is None or candidate.posting is None or self.posting == candidate.posting
            )
        ))


def _private_detail_negative(lead: HeadcountLabsLead, result: LeadVerificationResult) -> _PrivateNegativeScope:
    # This observes a terminal outcome on the actual existing single-posting
    # route, not a mirror's discovered URL or claim of closure. Recover the
    # board from the exact same request-coordinate constructor.
    provider = result.source if result.source in SINGLE_POSTING_PROVIDERS else None
    if provider is None or lead.ats_candidate is None or lead.ats_candidate.get("source") != provider:
        return _PrivateNegativeScope(provider)
    try:
        target = _source_target(lead)
        board = _private_board(provider, target.board_id)
    except (ValueError, TypeError, KeyError, AttributeError, AssertionError):
        board = None
    # Workday uses an external path rather than the requisition ID. A closed
    # detail response has no authoritative jobReqId to bind other path aliases;
    # conservatively hold this exact source board, not an index-supplied ID.
    posting = None if provider == "workday" else _private_posting(provider, lead.provider_posting_id)
    return _PrivateNegativeScope(provider, board, posting if board is not None else None)


@dataclass(frozen=True)
class _PrivateObservedForm:
    # Bind positive visible controls to the exact selected vacancy/application
    # pair actually probed, plus its observed final endpoint (possibly redirect).
    canonical: str = field(repr=False)
    apply: str | None = field(repr=False)
    observed_url: str = field(repr=False)
    body_sha256: str | None = field(default=None, repr=False)
    observed_at: datetime | None = field(default=None, repr=False)
    requests: int = 0

    @classmethod
    def capture(cls, job: Job, proof: ApplicationProof) -> _PrivateObservedForm | None:
        from job_scout.application_proof import _exact

        if (proof.status != "visible_application_controls" or not proof.requests or not proof.form_url
                or not _exact(job, proof.form_url) or not private_report_url_allowed(job.source, proof.form_url)):
            return None
        return cls(str(job.canonical_url), str(job.apply_url) if job.apply_url else None,
                   proof.form_url, proof.body_sha256, datetime.now(UTC), proof.requests)

    def matches(self, candidate: _PrivateSelectedCandidate) -> bool:
        return (candidate.canonical, candidate.apply) == (self.canonical, self.apply)


@dataclass(frozen=True)
class _PrivateSelectedCandidate:
    # Internal only until ciphertext-ready; no public summary or raw job data.
    job_id: str = field(repr=False)
    provider: str
    board: str | None = field(repr=False)
    posting: str | None = field(repr=False)
    canonical: str = field(repr=False)
    apply: str | None = field(repr=False)
    form_status: str | None = None
    observed_form: _PrivateObservedForm | None = field(default=None, repr=False)
    delivery_evidence: PrivateDeliveryEvidence | None = field(default=None, repr=False)

    def row(self, region: str) -> PrivateLinkRow | None:
        if self.form_status == "form_closed_signal":
            return None
        visible = (self.form_status == "visible_application_controls" and self.observed_form is not None
                   and self.observed_form.matches(self))
        url = self.observed_form.observed_url if visible else self.canonical
        if not private_report_url_allowed(self.provider, url):
            return None
        return PrivateLinkRow(self.provider, region, url, "employer_verified" if visible else "review", visible)


def _capture_delivery_evidence(*, job: Job, match: JobMatch, brief: SearchBrief,
                               record_id: str, detail_observed_at: datetime | None,
                               form: _PrivateObservedForm | None) -> PrivateDeliveryEvidence | None:
    if (detail_observed_at is None or form is None or form.observed_at is None
            or form.body_sha256 is None or not job.apply_url or job.posted_at is None
            or match.decision != "strong_match" or match.job_id != job.id
            or match.client_id != brief.client_id or not record_id):
        return None
    origin = job.raw_metadata.get("headcountlabs_discovery")
    if (not isinstance(origin, dict) or origin.get("headcountlabs_job_id") != record_id
            or origin.get("source_platform") != job.source):
        return None
    try:
        fields = {
            "id", "source", "source_job_id", "source_board_id", "title", "company", "employer_id",
            "job_url", "canonical_url", "apply_url", "location_text", "country", "region",
            "remote_status", "employment_type", "seniority", "content_fingerprint", "discovered_via",
        }
        projection = PrivateJobProjection(
            **job.model_dump(mode="json", include=fields),
            eligible_countries=tuple(sorted(job.eligible_countries)),
            posted_at=utc_text(job.posted_at), discovered_at=utc_text(job.discovered_at),
            last_seen_at=utc_text(job.last_seen_at),
            lever_recurring_attendance=job.raw_metadata.get(LEVER_PUBLIC_ATTENDANCE_KEY) is True,
        )
        return PrivateDeliveryEvidence(
            job=projection, source="headcountlabs", source_record_id=record_id, region="us",
            client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
            matcher_version=match.matcher_version, decision="strong_match",
            match_evaluated_at=utc_text(match.evaluated_at),
            detail_observed_at=utc_text(detail_observed_at), form_observed_at=utc_text(form.observed_at),
            form_url=form.observed_url, form_requests=form.requests, form_body_sha256=form.body_sha256,
            requires_employer_recheck=True,
        )
    except (ValueError, ValidationError, TypeError, OverflowError):
        return None


def _private_form_capable_leads(
    leads: Sequence[HeadcountLabsLead], counts: dict[str, int] | None = None,
) -> list[HeadcountLabsLead]:
    """Exact local prefilter for this one private US proof; no employer I/O."""
    selected: dict[tuple[str, str, str], HeadcountLabsLead] = {}
    ambiguous: set[tuple[str, str, str]] = set()
    identity_seen = 0

    def record(key: str) -> None:
        if counts is not None:
            counts[key] += 1

    for lead in leads:
        candidate = lead.ats_candidate
        source = lead.source_platform
        url = lead.discovered_url
        if source not in {"lever", "smartrecruiters"}:
            record("outside_private_provider_scope")
            continue
        if lead.rejection_reason is not None or lead.region != "us" or candidate is None:
            record("index_prefilter_rejected")
            continue
        if candidate.get("source") != source or not lead.provider_posting_id or not private_report_url_allowed(source, url):
            record("coordinate_unproved")
            continue
        try:
            target = _source_target(lead)
            parts = urlsplit(url).path.strip("/").split("/")
            posting = parts[1] if source == "lever" else parts[1].split("-", 1)[0]
            board = target.board_id
            if source == "lever":
                instance, _, site = board.partition(":")
                host = {"global": "jobs.lever.co", "eu": "jobs.eu.lever.co"}.get(instance)
                if urlsplit(url).hostname != host or parts[0] != site:
                    record("coordinate_unproved")
                    continue
            elif parts[0].casefold() != board.casefold():
                record("coordinate_unproved")
                continue
            if posting != lead.provider_posting_id:
                record("coordinate_unproved")
                continue
            evidence_id = lead.source_posting_evidence.get("source_posting_id")
            key = (source, board.casefold() if source == "smartrecruiters" else board, posting)
            identity_seen += 1
            if evidence_id is not None and (type(evidence_id) is not str or evidence_id != posting):
                ambiguous.add(key)
                continue
            if key in selected:
                ambiguous.add(key)  # Don't select conflicting or repeated observations.
            else:
                selected[key] = lead
        except (ValueError, KeyError, TypeError, IndexError):
            record("coordinate_unproved")
            continue
    eligible = [lead for key, lead in selected.items() if key not in ambiguous]
    if counts is not None:
        counts["eligible"] = len(eligible)
        counts["identity_ambiguous"] = identity_seen - len(eligible)
    return eligible


def _private_detail_partition(routing: dict[str, Any]) -> dict[str, int]:
    counts = dict.fromkeys(PRIVATE_US_DETAIL_KEYS, 0)
    for row in routing["jobs"]:
        requests = row["employer_requests"]
        if type(requests) is not int or requests not in {0, 1}:
            raise ValueError("private summary rejected")
        if not requests:
            continue
        verification = row["verification_status"]
        disposition = row["review_disposition"]
        if verification == "closed_at_employer":
            label = "closed"
        elif disposition == "rejected_stale":
            label = "stale"
        elif disposition == "rejected_unknown_age":
            label = "unknown_age"
        elif disposition == "rejected_brief":
            reasons = row["match_reasons"]
            if any(r == "title does not match a configured target role" or r.startswith(("excluded role:", "management/executive title", "seniority ")) for r in reasons):
                label = "role_rejected"
            elif any(r.startswith(("target market", "work eligibility", "explicit citizenship or work authorization")) for r in reasons):
                label = "region_rejected"
            elif any(r.startswith(("work mode", "remote status", "recurring in-person attendance")) for r in reasons):
                label = "work_mode_rejected"
            else:
                label = "other_brief_rejected"
        elif disposition == "selected_for_review":
            label = "selected_for_review"
        elif disposition == "suppressed_by_batch_gate":
            label = "batch_suppressed"
        elif verification in {"network_error", "provider_error", "malformed_response", "rate_limited"}:
            label = "provider_or_transport_held"
        else:
            label = "other_unconfirmed"
        counts[label] += 1
    return counts


def _private_form_partition(routing: dict[str, Any], physical_requests: int) -> dict[str, int]:
    counts = dict.fromkeys(PRIVATE_US_FORM_KEYS, 0)
    proof_requests = routing["application_proof_requests"]
    proofs = routing["application_proofs"]
    if set(proof_requests) != set(proofs):
        raise ValueError("private summary rejected")
    total_requests = 0
    for job, requests in proof_requests.items():
        if type(requests) is not int or not 0 <= requests <= 2:
            raise ValueError("private summary rejected")
        if not requests:
            continue
        total_requests += requests
        status = proofs[job]
        label = ("visible" if status == "visible_application_controls" else
                 "closed" if status == "form_closed_signal" else
                 "held_unknown" if status in {"form_request_held", "form_rate_limited", "form_body_held"}
                 or status.startswith("form_http_") else "unproved")
        counts[label] += 1
    if total_requests != physical_requests or sum(counts.values()) > 1:
        raise ValueError("private summary rejected")
    return counts


def verify_and_route_leads(
    leads: Sequence[HeadcountLabsLead],
    *,
    repository: Any,
    brief: SearchBrief,
    now: datetime,
    client: httpx.Client,
    max_employer_requests: int = 15,
    client_id: str | None = None,
    destination: Path | None = None,
    idempotency_key: str = "headcountlabs-review",
    check_application_forms: bool = False,
    ashby_review_state: AshbyBoardReviewState | None = None,
    ashby_review_boards: frozenset[str] = frozenset(),
    accept_ashby_publication: bool = False,
    employer_publication_gem_boards: frozenset[str] = frozenset(),
    employer_publication_teamtailor_boards: frozenset[str] = frozenset(),
    employer_publication_recruitee_boards: frozenset[str] = frozenset(),
    recruitee_observation_clock: Callable[[], datetime] | None = None,
    _capture_private_selected: Callable[[_PrivateSelectedCandidate], None] | None = None,
    _capture_private_negative: Callable[[_PrivateNegativeScope], None] | None = None,
    _capture_private_stale: Callable[[_PrivateNegativeScope], None] | None = None,
    _private_form_scope: bool = False,
) -> dict[str, Any]:
    """Verify preserved leads individually and route only verified matches into Review."""
    if _private_form_scope and (not check_application_forms or max_employer_requests != 5
                                or _capture_private_selected is None):
        raise ValueError("private form proof scope rejected")
    if accept_ashby_publication and (ashby_review_state is None or not ashby_review_boards):
        raise ValueError("Ashby publication proof requires explicit scoped board authorization")
    employer_publication_proofs = {}
    publication_scopes = {}
    if employer_publication_gem_boards:
        from job_scout.gem_identity import _GEM_BOARD, exact_gem_coordinates
        from job_scout.gem_publication import stage_gem_publication, verify_gem_publication

        if any(not _GEM_BOARD.fullmatch(board) for board in employer_publication_gem_boards):
            raise ValueError("Gem publication requires exact scoped board coordinates")
        publication_scopes["gem"] = (
            employer_publication_gem_boards, exact_gem_coordinates, verify_gem_publication, stage_gem_publication,
        )
    if employer_publication_teamtailor_boards:
        from job_scout.teamtailor_identity import _BOARD, exact_teamtailor_coordinates
        from job_scout.teamtailor_publication import (
            stage_teamtailor_publication,
            verify_teamtailor_publication,
        )

        if any(not _BOARD.fullmatch(board) for board in employer_publication_teamtailor_boards):
            raise ValueError("Teamtailor publication requires exact scoped board coordinates")
        publication_scopes["teamtailor"] = (
            employer_publication_teamtailor_boards, exact_teamtailor_coordinates,
            verify_teamtailor_publication, stage_teamtailor_publication,
        )
    if employer_publication_recruitee_boards:
        from job_scout.recruitee_identity import _BOARD, exact_recruitee_coordinates
        from job_scout.recruitee_publication import (
            stage_recruitee_publication,
            verify_recruitee_publication,
        )
        if any(not _BOARD.fullmatch(board) for board in employer_publication_recruitee_boards):
            raise ValueError("Recruitee publication requires exact scoped board coordinates")
        publication_scopes["recruitee"] = (
            employer_publication_recruitee_boards, exact_recruitee_coordinates,
            verify_recruitee_publication, stage_recruitee_publication,
        )
    if publication_scopes:
        DailyBatchStore(repository)
    aware_now = now.astimezone(UTC)
    target_client_id = client_id or brief.client_id
    out_destination = destination or Path("/tmp/headcountlabs-disposable-review.csv")

    results: list[LeadVerificationResult] = []
    employer_requests = 0
    verified_jobs: list[Job] = []
    matches_by_job_id: dict[str, JobMatch] = {}
    private_detail_times: dict[str, datetime] = {}
    disposition_counts: Counter[str] = Counter()
    deferred_counts: Counter[str] = Counter()

    # In the explicitly requested disposable form audit, protect a small
    # part of the existing shared cap from the detail loop. A one-request
    # run can only verify a listing; a two-request run can try one form GET.
    form_reserve = 0
    if check_application_forms and max_employer_requests >= 2 and any(
        lead.rejection_reason is None and lead.ats_candidate is not None
        and lead.ats_candidate.get("source") in {"smartrecruiters", "lever"}
        for lead in leads
    ):
        form_reserve = min(3, max(1, max_employer_requests // 3))
    if _private_form_scope:
        form_reserve = 2
    detail_request_cap = max_employer_requests - form_reserve

    workable_deferred = False
    ashby_evidence_ids: set[tuple[str, str]] = set()
    ashby_verified_ids: set[tuple[str, str]] = set()
    ashby_publication_proofs: dict[str, AshbyPublicationProof] = {}
    ashby_negatives = (
        {identity for lead in leads if (identity := known_ashby_withdrawal(lead, brief))}
        if ashby_review_state is not None else set()
    )
    ashby_rejected_index_ids = {lead.job_id for lead in leads if lead.rejection_reason}
    publication_seen = set()
    publication_throttled = set()
    publication_negatives = set()
    negative_job_ids = set()
    for candidate in leads:
        provider = candidate.source_platform
        if provider not in publication_scopes or candidate.rejection_reason in (None, "unsupported_source"):
            continue
        negative_job_ids.add((provider, candidate.job_id))
        exact = publication_scopes[provider][1](candidate.private_review_url)
        if provider == "gem":  # preserve the existing Gem index negative contract
            publication_negatives.add((provider, candidate.provider_posting_id))
        elif exact is not None and (provider == "recruitee" or exact[1] == candidate.provider_posting_id):
            publication_negatives.add((provider, exact))
    for lead in leads:
        if lead.source_platform in publication_scopes:
            source = lead.source_platform
            boards, exact_coordinates, verify_publication, stage_publication = publication_scopes[source]
            coord = exact_coordinates(lead.private_review_url)
            identity = (source, coord)
            job, proof = None, None
            if coord and identity in publication_seen:
                status, requests = "duplicate_publication", 0
            elif ((source, lead.job_id) in negative_job_ids
                  or (source, lead.provider_posting_id if source == "gem" else coord) in publication_negatives):
                status, requests = "known_index_contradiction", 0
            elif source in publication_throttled or employer_requests >= detail_request_cap:
                status, requests = "deferred_request_budget_or_throttled", 0
            else:
                status, requests, job, proof = verify_publication(
                    lead, brief, now=aware_now, client=client, repository=repository,
                    authorized_boards=boards,
                    remaining_requests=detail_request_cap-employer_requests,
                    **({"observation_clock": recruitee_observation_clock} if source == "recruitee" else {}),
                )
            if requests and coord:
                publication_seen.add(identity)
            employer_requests += requests
            if status in {"retry", "form_rate_limited"}:
                publication_throttled.add(source)
            if job is not None and proof is not None:
                if stage_publication(repository, job, brief, proof, now=proof.verified_at if source == "recruitee" else aware_now):
                    match = match_job(job, brief)
                    matches_by_job_id[job.id] = match
                    verified_jobs.append(job)
                    employer_publication_proofs[job.id] = proof
                    results.append(LeadVerificationResult(
                        headcountlabs_job_id=lead.job_id, region=lead.region, employer=job.company,
                        title=job.title, source=source, provider_posting_id=job.source_job_id,
                        official_url=str(job.canonical_url), verification_status=status,
                        employer_requests=requests, freshness_status="fresh_72h",
                        match_decision=match.decision, review_disposition="candidate_for_review", job=job,
                    ))
                    continue
                status = "known_edit_or_contradiction"
            results.append(LeadVerificationResult(
                headcountlabs_job_id=lead.job_id, region=lead.region, employer=lead.employer_name,
                title=lead.title, source=source, provider_posting_id=lead.provider_posting_id,
                official_url=lead.private_review_url, verification_status=status,
                employer_requests=requests, review_disposition=source + "_" + status,
            ))
            continue
        if (
            ashby_review_state is not None and lead.rejection_reason is None
            and lead.source_platform == "ashby" and lead.ats_candidate is not None
            and str(lead.ats_candidate.get("target_identity", "")).removeprefix("ashby:") in ashby_review_boards
            and lead.job_id not in ashby_rejected_index_ids
            and (lead.ats_candidate["target_identity"].removeprefix("ashby:"), lead.provider_posting_id) not in ashby_negatives
        ):
            board = lead.ats_candidate["target_identity"].removeprefix("ashby:")
            identity = (board, lead.provider_posting_id)
            candidate_job, publication_proof = None, None
            if identity in ashby_verified_ids:
                status, evidence, requests = "duplicate_publication", None, 0
            elif accept_ashby_publication:
                status, evidence, requests, candidate_job, publication_proof = verify_ashby_publication(
                    lead, brief, employer=f"Ashby account: {board}", now=aware_now, client=client,
                    state=ashby_review_state, remaining_requests=detail_request_cap - employer_requests,
                    repository=repository,
                )
            else:
                status, evidence, requests = observe_ashby_board_review(
                    lead, brief, employer=f"Ashby account: {board}", now=aware_now, client=client,
                    state=ashby_review_state, remaining_requests=detail_request_cap - employer_requests,
                )
            employer_requests += requests
            if candidate_job is not None and publication_proof is not None:
                # Strict exact control already matched, but use the same normal
                # matcher/evidence/history pipeline. Only disposable callers opt in.
                match = match_job(candidate_job, brief)
                if stage_verified_ashby_publication(
                    repository, candidate_job, match, publication_proof, ashby_review_state, aware_now,
                ):
                    matches_by_job_id[candidate_job.id] = match
                    verified_jobs.append(candidate_job)
                    ashby_verified_ids.add(identity)
                    ashby_publication_proofs[candidate_job.id] = publication_proof
                    results.append(LeadVerificationResult(
                        headcountlabs_job_id=lead.job_id, region=lead.region,
                        employer=candidate_job.company, title=candidate_job.title, source="ashby",
                        provider_posting_id=candidate_job.source_job_id, official_url=str(candidate_job.canonical_url),
                        verification_status="employer_publication_verified", employer_requests=requests,
                        freshness_status="fresh_72h", match_decision=match.decision,
                        review_disposition="candidate_for_review", job=candidate_job,
                    ))
                    continue
                status = "known_edit_or_contradiction"
            if evidence is not None:
                identity = (evidence.board, str(evidence.provider_posting_id))
                if identity in ashby_evidence_ids:
                    status = "duplicate_review"
                ashby_evidence_ids.add(identity)
            results.append(LeadVerificationResult(
                headcountlabs_job_id=lead.job_id, region=lead.region, employer=lead.employer_name,
                title=lead.title, source="ashby", provider_posting_id=lead.provider_posting_id,
                official_url=lead.discovered_url, verification_status=status, employer_requests=requests,
                review_disposition="ashby_" + status,
            ))
            if status.startswith("deferred_"):
                deferred_counts[status] += 1
            continue
        if (
            lead.rejection_reason is None
            and lead.ats_candidate is not None
            and str(lead.ats_candidate["source"]) in SINGLE_POSTING_PROVIDERS
            and employer_requests >= detail_request_cap
        ):
            deferred = LeadVerificationResult(
                headcountlabs_job_id=lead.job_id,
                region=lead.region,
                employer=lead.employer_name,
                title=lead.title,
                source=str(lead.ats_candidate["source"]),
                provider_posting_id=lead.provider_posting_id,
                official_url=lead.discovered_url,
                verification_status="deferred_request_budget",
                employer_requests=0,
                review_disposition="deferred_request_budget",
                discovery_evidence=dict(lead.source_posting_evidence),
            )
            results.append(deferred)
            deferred_counts["deferred_request_budget"] += 1
            continue

        if (
            workable_deferred and lead.rejection_reason is None and lead.ats_candidate
            and lead.ats_candidate.get("source") == "workable"
        ):
            result = LeadVerificationResult(
                headcountlabs_job_id=lead.job_id, region=lead.region,
                employer=lead.employer_name, title=lead.title, source="workable",
                provider_posting_id=lead.provider_posting_id, official_url=lead.discovered_url,
                verification_status="deferred_provider_throttled", employer_requests=0,
                review_disposition="deferred_provider_throttled",
                discovery_evidence=dict(lead.source_posting_evidence),
            )
        else:
            result = verify_single_posting(lead, client=client, now=aware_now)
        if (_capture_private_negative is not None and result.verification_status == "closed_at_employer"
                and result.employer_requests > 0):
            _capture_private_negative(_private_detail_negative(lead, result))
        if (_capture_private_stale is not None and result.job is not None and result.employer_requests > 0
                and result.freshness_status == "stale_over_72h"):
            # Only a later exact normalized employer publication can
            # contradict an earlier selected fresh result. Unknown dates or
            # region/matcher rejections are not authoritative staleness.
            actual = result.job
            _capture_private_stale(_PrivateNegativeScope(
                actual.source, _private_board(actual.source, actual.source_board_id),
                _private_posting(actual.source, actual.source_job_id),
            ))
        if result.source == "workable" and result.verification_status == "rate_limited":
            workable_deferred = True
        employer_requests += result.employer_requests
        if result.verification_status.startswith("deferred_"):
            deferred_counts[result.verification_status] += 1

        if result.job is not None:
            job = result.job
            if _private_form_scope and result.verification_status == "verified" and result.employer_requests == 1:
                private_detail_times[job.id] = datetime.now(UTC)
            match = match_job(job, brief)
            repository.upsert_job(job)
            repository.save_match(match)
            matches_by_job_id[job.id] = match
            verified_jobs.append(job)
            fresh = result.freshness_status
            if fresh == "stale_over_72h":
                disposition = "rejected_stale"
            elif fresh in {"unknown_posting_age", "future_timestamp"}:
                disposition = "rejected_unknown_age"
            elif match.decision != "strong_match":
                disposition = "rejected_brief"
            else:
                disposition = "candidate_for_review"
            result = LeadVerificationResult(
                **{
                    **asdict(result),
                    "match_decision": match.decision,
                    "match_reasons": tuple(match.rejection_reasons),
                    "review_disposition": disposition,
                }
            )
        results.append(result)
        if _private_form_scope and result.verification_status in {
            "network_error", "provider_error", "malformed_response", "rate_limited",
        }:
            break

    batch_selected_ids: set[str] = set()
    batch_counts: dict[str, int] = {}
    if verified_jobs:
        candidate_ids = tuple(dict.fromkeys(j.id for j in verified_jobs))
        evidence_digest = DailyBatchStore(repository).evidence_digest(target_client_id, candidate_ids)
        batch_evaluated_at = max(
            [aware_now] + [proof.verified_at for proof in employer_publication_proofs.values()
                          if proof.source == "recruitee"],
        )
        batch_result = prepare_daily_batch(
            repository=repository,
            request=DailyBatchRequest(
                client_id=target_client_id,
                destination=str(out_destination),
                idempotency_key=idempotency_key,
                requested_quota=max(len(candidate_ids), 1),
                include_needs_review=False,
                max_jobs_per_employer_per_batch=brief.delivery_policy.max_jobs_per_employer_per_batch,
                employer_cooldown_days=brief.delivery_policy.employer_cooldown_days,
                max_posting_age_hours=MAX_AGE_HOURS,
                unknown_posting_age_policy="reject",
                freshness_evaluated_at=batch_evaluated_at,
                evidence_scope_id="headcountlabs-job-verify",
                evaluation_id=idempotency_key,
                candidate_job_ids=candidate_ids,
                evidence_sha256=evidence_digest,
                ashby_publication_proofs=tuple(ashby_publication_proofs.values()) if accept_ashby_publication else None,
                employer_publication_proofs=tuple(employer_publication_proofs.values()) if publication_scopes else None,
            ),
        )
        batch_selected_ids = {item.representative_job_id for item in batch_result.items}
        batch_counts = batch_result.counts.model_dump()

    finalized_results: list[LeadVerificationResult] = []
    for res in results:
        if res.job is not None:
            if res.job.id in batch_selected_ids:
                res = LeadVerificationResult(**{**asdict(res), "review_disposition": "selected_for_review"})
            elif res.review_disposition == "candidate_for_review":
                res = LeadVerificationResult(**{**asdict(res), "review_disposition": "suppressed_by_batch_gate"})
        disposition_counts[res.review_disposition or "unknown"] += 1
        finalized_results.append(res)

    # Optional disposable evidence only. Existing selection/history is unchanged,
    # and probes share the original employer request cap. No production call site
    # enables this option or treats a form as verified delivery.
    application_proofs: dict[str, str] = {}
    application_proof_requests: dict[str, int] = {}
    private_observed_forms: dict[str, _PrivateObservedForm] = {}
    if check_application_forms:
        halted = any(res.verification_status == "rate_limited" for res in finalized_results)
        if _private_form_scope:
            halted = halted or any(res.verification_status in {
                "network_error", "provider_error", "malformed_response",
            } for res in finalized_results)
        for job in verified_jobs:
            if job.id not in batch_selected_ids or job.id in application_proofs:
                continue
            if job.id in ashby_publication_proofs or job.id in employer_publication_proofs:
                application_proofs[job.id] = "visible_application_controls"
                application_proof_requests[job.id] = 0  # Already counted by exact publication verifier.
                continue
            if halted:
                application_proofs[job.id] = "form_rate_limit_held"
                application_proof_requests[job.id] = 0
                continue
            proof = probe_application(
                job, client, remaining_requests=(min(2, max_employer_requests - employer_requests)
                                                 if _private_form_scope else max_employer_requests - employer_requests),
                **({"retain_observed_form_url": True} if _capture_private_selected is not None else {}),
            )
            if _capture_private_selected is not None and (observed := _PrivateObservedForm.capture(job, proof)) is not None:
                private_observed_forms[job.id] = observed
            employer_requests += proof.requests
            application_proofs[job.id] = proof.status
            application_proof_requests[job.id] = proof.requests
            if proof.status == "form_rate_limited":
                halted = True
            if _private_form_scope and proof.requests:
                break  # At most one exact selected job's form, including same-job redirect.

    if _capture_private_selected is not None:
        # The last actual observation for each selected exact job must itself
        # be fresh and strong. Never derive evidence from index-only hints,
        # the public aggregate, or suppressed/unknown/closed observations.
        latest = {res.job.id: res for res in finalized_results if res.job is not None}
        for job_id in sorted(batch_selected_ids):
            res = latest.get(job_id)
            if (res is None or res.freshness_status != "fresh_72h" or res.match_decision != "strong_match"
                    or res.review_disposition != "selected_for_review" or res.job is None):
                continue
            job = res.job
            _capture_private_selected(_PrivateSelectedCandidate(
                job.id, job.source, _private_board(job.source, job.source_board_id),
                _private_posting(job.source, job.source_job_id), str(job.canonical_url),
                str(job.apply_url) if job.apply_url else None, application_proofs.get(job.id),
                private_observed_forms.get(job.id),
                _capture_delivery_evidence(
                    job=job, match=matches_by_job_id[job.id], brief=brief,
                    record_id=res.headcountlabs_job_id, detail_observed_at=private_detail_times.get(job.id),
                    form=private_observed_forms.get(job.id),
                ) if _private_form_scope else None,
            ))

    return {
        **({"application_proofs": application_proofs,
            "application_proof_requests": application_proof_requests} if check_application_forms else {}),
        **({"ashby_employer_review_count": len(ashby_evidence_ids)} if ashby_review_state is not None else {}),
        **({"ashby_publication_verified_count": len(ashby_publication_proofs)} if accept_ashby_publication else {}),
        "total_leads": len(finalized_results),
        "employer_requests_sent": employer_requests,
        "verified_at_employer": len(verified_jobs),
        "selected_for_review": len(batch_selected_ids),
        "deferred_counts": dict(sorted(deferred_counts.items())),
        "dispositions": dict(sorted(disposition_counts.items())),
        "batch_counts": batch_counts,
        "selected_job_ids": sorted(batch_selected_ids),
        "jobs": [r.public_summary() for r in finalized_results],
    }


def _make_control_lead(
    job_id: str,
    url: str,
    source: str,
    *,
    region: str = "us",
    country: str = "US",
    title: str = "Software Engineer",
    employer: str = "Control Corp",
) -> HeadcountLabsLead:
    return extract_headcountlabs_lead(
        {
            "job_id": job_id,
            "employer_name": {"state": "known", "value": employer},
            "title": {"state": "known", "value": title},
            "work_arrangement": {"state": "known", "value": "remote"},
            "locations": [{"state": "known", "value": {"country": country}}],
            "currentness": "current",
            "stale": False,
            "postings": [
                {
                    "source": source,
                    "posting_status": "listed",
                    "posting_url": {"state": "known", "value": url},
                    "application_url": {"state": "known", "value": url},
                    "source_posted_at": None,
                }
            ],
        },
        region=region,
        allowed_countries=set(US_REGION_COUNTRIES) if region == "us" else set(EUROPE_REGION_COUNTRIES),
    )


def _europe_rehearsal_brief(
    us_brief: SearchBrief, countries: Sequence[str],
) -> SearchBrief:
    # No implicit European scope, no production profile or destination lookup.
    codes = tuple(countries)
    if (
        not codes or len(set(codes)) != len(codes)
        or any(code not in EUROPE_REGION_COUNTRIES for code in codes)
    ):
        raise ValueError("Europe rehearsal requires distinct explicit European ISO country codes")
    data = us_brief.model_dump(mode="json")
    data["client_id"] = EUROPE_CLIENT_ID
    data["target_market"]["countries"] = [country_name(code) for code in codes]
    brief = SearchBrief.model_validate(data)
    if not approved_europe_brief(brief):
        raise ValueError("Europe rehearsal requires the existing strict paired brief")
    return brief


def _dual_discovery_status(raw: dict[str, Any], record_cap: int) -> str:
    """Distinguish successful bounded sampling from interrupted discovery."""
    status = raw["status"]
    if status not in {"success", "partial"}:
        return status
    if raw.get("reason") or raw.get("error") or raw.get("http_status"):
        return "partial"
    bounded = False
    for name in ("us", "eu"):
        region = raw.get("regions", {}).get(name, {})
        region_status = region.get("status")
        if region.get("error"):
            return "partial"
        if (
            region_status == "success" and not region.get("reason")
            and not region.get("stopped_reason") and region.get("countries_queried")
        ):
            continue
        if (
            region_status == "partial" and not region.get("reason")
            and region.get("stopped_reason") == "quota_or_run_record_cap"
            and region.get("records_consumed", 0) > 0 and region.get("countries_queried")
        ):
            bounded = True
            continue
        if (
            region_status == "skipped" and region.get("reason") == "run_record_cap"
            and not region.get("stopped_reason") and raw.get("records_consumed") == record_cap
        ):
            bounded = True
            continue
        return "partial"
    if bounded:
        # A true provider quota stop is not a deliberately bounded run, even
        # when the regional loop reports a combined quota/run-budget reason.
        if (
            status == "partial" and isinstance(raw.get("monthly_records_remaining_in_cap"), int)
            and raw["monthly_records_remaining_in_cap"] > 0
        ):
            return "bounded_complete"
        return "partial"
    return status


def _run_dual_region_rehearsal(
    *, repository: Any, directory: Path, us_brief: SearchBrief, eu_brief: SearchBrief,
    hcl_client: httpx.Client, ats_client: httpx.Client, api_key: str, now: datetime,
    max_records: int, max_employer_requests: int, check_application_forms: bool,
    ashby_review_boards: frozenset[str] = frozenset(),
    accept_ashby_publication: bool = False,
    private_rows: list[PrivateLinkRow] | None = None,
) -> dict[str, Any]:
    """Collect through real regional discovery and reuse disposable Review routing."""
    leads: dict[str, list[HeadcountLabsLead]] = {"us": [], "eu": []}

    def collect(found: Sequence[HeadcountLabsLead], brief: SearchBrief | None, _at: datetime) -> dict[str, int]:
        if brief is None or brief.client_id not in {us_brief.client_id, eu_brief.client_id}:
            raise ValueError("Invalid rehearsal brief scope")
        region = "us" if brief.client_id == us_brief.client_id else "eu"
        leads[region].extend(found)
        return {}

    record_cap = min(max_records, 25)
    employer_cap = min(max_employer_requests, 15)
    raw = HeadcountLabsDiscovery(
        hcl_client, SourceDiscoveryStore(repository), api_key=api_key, enabled=True,
        monthly_record_cap=MONTHLY_RECORD_CAP, max_records_per_run=record_cap,
        max_requests_per_run=12, us_brief=us_brief, eu_brief=eu_brief,
        allow_unconfigured_europe=False, lead_handler=collect,
    ).discover(base_target_identities=set(), observed_at=now)
    if raw["records_consumed"] > record_cap:
        raise ValueError("Provider exceeded isolated record allowance")

    remaining = employer_cap
    halted = False
    verification_interrupted = False
    regions: dict[str, dict[str, Any]] = {}
    ashby_state = AshbyBoardReviewState() if ashby_review_boards else None
    unattempted_forms: list[tuple[str, Job]] = []
    attempted_form_ids: set[str] = set()
    selected_private: dict[tuple[str, str], _PrivateSelectedCandidate] = {}
    private_negatives: list[_PrivateNegativeScope] = []

    def hold_later_stale(scope: _PrivateNegativeScope) -> None:
        # The same-region latest observation already controls capture. Only
        # retain a stale contradiction to previously captured regional rows,
        # not a stale observation before any independent fresh selection.
        if any(scope.matches(candidate) for candidate in selected_private.values()):
            private_negatives.append(scope)

    private_unknown_error = False
    peer_search = raw.get("regions", {}).get("eu", {})
    # Both index searches finished before employer verification. Only an
    # independently completed, genuinely empty peer needs no reserved slice.
    # A partial, failed, skipped or nonempty peer keeps its existing allocation.
    empty_peer_complete = (
        peer_search.get("status") == "success"
        and not peer_search.get("stopped_reason") and not peer_search.get("reason")
        and not peer_search.get("retry_required") and not raw.get("reason")
        and type(peer_search.get("raw_leads")) is int and peer_search["raw_leads"] == 0
        and type(peer_search.get("records_consumed")) is int and peer_search["records_consumed"] == 0
        and bool(peer_search.get("countries_queried")) and not peer_search.get("failures_by_reason")
        and not leads["eu"]
    )
    for region, brief in (("us", us_brief), ("eu", eu_brief)):
        # The peer receives unused capacity; neither can exceed the total cap.
        cap = (remaining if region == "eu" or empty_peer_complete
               else min(remaining, (employer_cap + 1) // 2))
        prior_region_rate_limited = halted
        routing = verify_and_route_leads(
            leads[region], repository=repository, brief=brief, now=now,
            client=ats_client, max_employer_requests=0 if halted else cap,
            destination=directory / f"{region}-rehearsal.csv",
            idempotency_key=f"hcl-dual-rehearsal-{region}",
            check_application_forms=check_application_forms,
            ashby_review_state=ashby_state if not halted else None,
            ashby_review_boards=ashby_review_boards,
            accept_ashby_publication=accept_ashby_publication and not halted,
            _capture_private_selected=(
                lambda candidate, region=region: selected_private.__setitem__((region, candidate.job_id), candidate)
            ) if private_rows is not None else None,
            _capture_private_negative=private_negatives.append if private_rows is not None else None,
            _capture_private_stale=hold_later_stale if private_rows is not None else None,
        )
        remaining -= routing["employer_requests_sent"]
        if remaining < 0:
            raise ValueError("Isolated employer request cap exceeded")
        proofs = Counter(routing.get("application_proofs", {}).values())
        halted = halted or bool(
            proofs.get("form_rate_limited")
            or any(job["verification_status"] == "rate_limited" for job in routing["jobs"])
        )
        verification_interrupted = verification_interrupted or bool(
            halted or any(
                job["verification_status"] in {"network_error", "provider_error", "malformed_response"}
                or job["verification_status"].startswith("form_http_")
                for job in routing["jobs"]
            ) or any(
                disposition == "form_request_held" or disposition.startswith("form_http_")
                for disposition in proofs
            )
        )
        if private_rows is not None:
            private_unknown_error = private_unknown_error or any(
                job["verification_status"] in {"network_error", "provider_error", "malformed_response"}
                or job["verification_status"].startswith("form_http_") for job in routing["jobs"]
            ) or any(label == "form_request_held" or label.startswith("form_http_") for label in proofs)
        # Exact identity mapping in the private/saved aggregate report contains
        # only supported provider IDs, no board names, job links or raw text.
        proof_postings = []
        if check_application_forms:
            attempted_form_ids.update(job_id for job_id, count in routing["application_proof_requests"].items() if count)
            with repository.connect() as connection:
                for job_id, status in routing["application_proofs"].items():
                    row = connection.execute(
                        "SELECT source, source_job_id, payload_json FROM jobs WHERE id=?", (job_id,),
                    ).fetchone()
                    if row and row["source"] in SINGLE_POSTING_PROVIDERS | {"ashby"} and re.fullmatch(
                        r"[A-Za-z0-9_-]{1,100}", row["source_job_id"]
                    ):
                        proof_postings.append({
                            "source": row["source"], "posting_id": row["source_job_id"], "status": status,
                        })
                        # Only probes never sent at all can reclaim peer capacity.
                        # A redirect that consumed a GET is not retried.
                        if status == "budget_held" and routing["application_proof_requests"].get(job_id) == 0:
                            unattempted_forms.append((region, Job.model_validate_json(row["payload_json"])))
        # A shared halt can leave unused budget; report that cause rather than
        # implying the peer exhausted its employer-request allocation. This
        # is diagnostic only: the zero-cap routing and global halt are unchanged.
        if prior_region_rate_limited:
            for count_key in ("deferred_counts", "dispositions"):
                counts = routing[count_key]
                if "deferred_request_budget" in counts:
                    counts["deferred_prior_region_rate_limit"] = counts.pop("deferred_request_budget")
        regions[region] = {
            **({"verification_stop_reason": "prior_region_rate_limit"} if prior_region_rate_limited else {}),
            "search_status": raw.get("regions", {}).get(region, {}).get("status", "not_reached"),
            "search_stop_reason": (raw.get("regions", {}).get(region, {}).get("stopped_reason")
                                   or raw.get("regions", {}).get(region, {}).get("reason")),
            "indexed_leads": len(leads[region]),
            "employer_requests_sent": routing["employer_requests_sent"],
            "verified_at_employer": routing["verified_at_employer"],
            "eligible_review_count": routing["selected_for_review"],
            **({"ashby_employer_review_count": routing.get("ashby_employer_review_count", 0)}
               if ashby_state is not None else {}),
            **({"ashby_publication_verified_count": routing.get("ashby_publication_verified_count", 0)}
               if accept_ashby_publication else {}),
            "deferred_counts": routing["deferred_counts"],
            "dispositions": routing["dispositions"],
            **({
                "application_proofs": dict(sorted(proofs.items())),
                "application_proof_postings": proof_postings,
            } if check_application_forms else {}),
        }

    # Once both regions have had their initial slice, recycle slack only for
    # previously unattempted selected forms. Never repeat details or a partial
    # redirect, and stop on interruptions/throttling. The shared cap is unchanged.
    if check_application_forms and not halted and not verification_interrupted:
        for region, job in unattempted_forms:
            if remaining <= 0:
                break
            if job.id in attempted_form_ids:
                continue
            result = regions[region]
            posting = [p for p in result["application_proof_postings"]
                       if p["source"] == job.source and p["posting_id"] == job.source_job_id]
            # The public diagnostic identity is intentionally board-free. Do not
            # rewrite ambiguous posting identities or probe them again.
            if len(posting) != 1 or posting[0]["status"] != "budget_held":
                continue
            proof = probe_application(job, ats_client, remaining_requests=remaining,
                                      **({"retain_observed_form_url": True} if private_rows is not None else {}))
            remaining -= proof.requests
            if remaining < 0:
                raise ValueError("Isolated employer request cap exceeded")
            if proof.requests:
                attempted_form_ids.add(job.id)
            result["employer_requests_sent"] += proof.requests
            counts = result["application_proofs"]
            counts["budget_held"] -= 1
            if not counts["budget_held"]:
                del counts["budget_held"]
            counts[proof.status] = counts.get(proof.status, 0) + 1
            posting[0]["status"] = proof.status
            if private_rows is not None and (region, job.id) in selected_private:
                key = (region, job.id)
                selected_private[key] = replace(selected_private[key], form_status=proof.status,
                                                observed_form=_PrivateObservedForm.capture(job, proof))
            if private_rows is not None and (proof.status == "form_request_held" or proof.status.startswith("form_http_")):
                private_unknown_error = True
            if proof.status in {"form_rate_limited", "form_request_held"} or proof.status.startswith("form_http_"):
                verification_interrupted = True
                break

    # Counts are per region, not a de-duplicated delivered yield. Never return
    # raw posting data/URLs or provider exception text in this rehearsal mode.
    discovery_status = _dual_discovery_status(raw, record_cap)
    status = ("partial" if verification_interrupted and discovery_status in {"success", "bounded_complete"}
              else discovery_status)
    private_report_status = None
    if private_rows is not None:
        # Controlled quota/throttle partials can preserve already selected
        # exact fresh evidence without changing the failed aggregate status.
        # Unknown/provider/transport/shape errors or no useful typed evidence
        # remain withheld. No retry or extra request is introduced.
        controlled_partial = status == "partial" and (
            (verification_interrupted and discovery_status in {"success", "bounded_complete"})
            or raw.get("reason") in {"rate_limited", "quota_exhausted", "daily_request_cap", "run_request_cap"}
        )
        if not private_unknown_error and (status in {"success", "bounded_complete"} or controlled_partial):
            # Both detail and form negative observations apply across region
            # and repeated records. Match employer request identities, not
            # friendly slugs, raw index URLs or a positive-job-only result.
            private_negatives.extend(_PrivateNegativeScope(candidate.provider, candidate.board, candidate.posting)
                                     for candidate in selected_private.values()
                                     if candidate.form_status == "form_closed_signal")
            unique = {}
            conflicts = set()
            for (region, _job_id), candidate in selected_private.items():
                if any(negative.matches(candidate) for negative in private_negatives):
                    continue
                row = candidate.row(region)
                if row is None:
                    continue
                coordinate = (row.region, row.provider, row.url)
                if coordinate in unique and unique[coordinate] != row:
                    conflicts.add(coordinate)
                unique.setdefault(coordinate, row)
            private_rows.extend(value for coordinate, value in unique.items() if coordinate not in conflicts)
        private_report_status = "sealed" if private_rows else "withheld"
        # Default legacy aggregate unchanged. Private mode need not retain
        # exact posting IDs even in its ephemeral count-only report.
        for result in regions.values():
            result.pop("application_proof_postings", None)
    return {
        **({"private_report_status": private_report_status, "private_report_rows": len(private_rows)}
           if private_rows is not None else {}),
        "mode": "headcountlabs_dual_region_rehearsal",
        "status": status,
        "discovery_status": raw["status"],
        "reason": raw.get("reason") or ("employer_verification_incomplete" if verification_interrupted else None),
        "production_writes": False,
        "attribution": HEADCOUNTLABS_ATTRIBUTION,
        "api_requests_sent": raw["requests_sent"],
        "api_records_consumed": raw["records_consumed"],
        "monthly_records_used": raw.get("monthly_records_used"),
        "monthly_record_cap": MONTHLY_RECORD_CAP,
        "europe_rehearsal_countries": list(explicit_europe_countries(eu_brief)),
        "record_cap": record_cap,
        "employer_request_cap": employer_cap,
        "employer_requests_sent": employer_cap - remaining,
        "regions": regions,
    }


def run_live_job_level_check(
    *,
    max_records: int = 25,
    max_employer_requests: int = 15,
    output: Path | None = None,
    api_key: str | None = None,
    now: datetime | None = None,
    hcl_client: httpx.Client | None = None,
    ats_client: httpx.Client | None = None,
    check_application_forms: bool = False,
    europe_rehearsal_countries: Sequence[str] | None = None,
    ashby_review_boards: Sequence[str] = (),
    accept_ashby_publication: bool = False,
    private_report_recipient: str | None = None,
    private_report_output: Path | None = None,
    private_report_run_id: int | None = None,
    private_report_attempt: int | None = None,
    private_us_once: bool = False,
    private_delivery_evidence_output: Path | None = None,
) -> dict[str, Any]:
    """Bounded, free-tier live auth/count/job-level check into disposable SQLite Review.

    Never writes to Neon, Sheets, or any production destination.
    """
    private_requested = any(value is not None for value in (
        private_report_recipient, private_report_output, private_report_run_id, private_report_attempt,
    ))
    if private_delivery_evidence_output is not None and not private_us_once:
        raise ValueError("private delivery evidence rejected")
    if private_us_once and (private_delivery_evidence_output is None
                            or private_delivery_evidence_output.exists()
                            or private_delivery_evidence_output.is_symlink()
                            or not private_delivery_evidence_output.parent.is_dir()
                            or (private_report_output is not None
                                and private_delivery_evidence_output.resolve() == private_report_output.resolve())
                            or (output is not None and private_delivery_evidence_output.resolve() == output.resolve())):
        raise ValueError("private delivery evidence rejected")
    if private_us_once and (not private_requested or max_records != PRIVATE_US_RECORD_CAP or max_employer_requests != 5
                            or not check_application_forms or europe_rehearsal_countries is not None):
        raise ValueError("private link report rejected")
    if private_requested:
        if (private_report_recipient is None or private_report_output is None
                or private_report_run_id is None or private_report_attempt is None
                or (europe_rehearsal_countries is None and not private_us_once) or ashby_review_boards or accept_ashby_publication
                or not private_report_output.parent.is_dir()
                or private_report_output.exists() or private_report_output.is_symlink()
                or (output is not None and output.resolve() == private_report_output.resolve())):
            raise ValueError("private link report rejected")
        if (private_report_run_id, private_report_attempt) != private_report_workflow_context(os.environ, us_once=private_us_once):
            raise ValueError("private link report rejected")
        validate_private_report_recipient(private_report_recipient, run_id=private_report_run_id, attempt=private_report_attempt)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if (
        len(ashby_review_boards) > 3 or len(set(ashby_review_boards)) != len(ashby_review_boards)
        or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", board)
               for board in ashby_review_boards)
    ):
        raise ValueError("Ashby Review requires at most three explicit board tokens")
    approved_ashby = frozenset(ashby_review_boards)
    if accept_ashby_publication and not approved_ashby:
        raise ValueError("Ashby publication proof requires explicit scoped board authorization")
    eu_brief = None
    if europe_rehearsal_countries is not None:
        rehearsal_us = load_us_brief()
        assert rehearsal_us is not None
        eu_brief = _europe_rehearsal_brief(rehearsal_us, europe_rehearsal_countries)
    key = resolve_api_key(api_key)
    if key is None:
        return {
            "mode": ("headcountlabs_dual_region_rehearsal" if eu_brief is not None
                     else "headcountlabs_live_job_check"),
            "status": "skipped",
            "reason": "missing_api_key",
            "production_writes": False,
            "api_records_consumed": 0,
            "employer_requests_sent": 0,
        }

    us_brief = load_us_brief()
    assert us_brief is not None
    posted_since = (current - timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ")
    title_expr = build_title_advanced(us_brief)
    safe_max_records = min(max(int(max_records), 1), 100)
    safe_max_employer = min(max(int(max_employer_requests), 1), 30)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        if private_requested:
            # Never let an inherited deployment backend select Neon/Turso.
            # Private preflight above rejects remote credentials before key/API.
            from job_scout.storage.sqlite import SQLiteRepository

            repo = SQLiteRepository(tmp_dir / "disposable_review.sqlite3")
        else:
            repo = create_repository(tmp_dir / "disposable_review.sqlite3")
        store = SourceDiscoveryStore(repo)
        own_hcl = hcl_client is None
        own_ats = ats_client is None
        client_hcl = hcl_client or httpx.Client(
            timeout=httpx.Timeout(30.0), headers={"User-Agent": HEADCOUNTLABS_USER_AGENT},
            **({"trust_env": False} if private_requested else {}),
        )
        client_ats = ats_client or httpx.Client(
            timeout=httpx.Timeout(20.0), headers={"User-Agent": _USER_AGENT},
            **({"trust_env": False} if private_requested else {}),
        )
        # Count physical requests, including redirect hops, before transport.
        # These fresh private-mode clients have no retry transport configured.
        physical = {"index": 0, "employer": 0}
        employer_steps = {"detail": 0, "form": 0}
        list_attempted = False
        raw_records = None
        provider_charge = None

        def charge(kind, maximum):
            def check(request):
                nonlocal list_attempted
                if request.method != "GET" or physical[kind] >= maximum:
                    raise httpx.RequestError("isolated request held", request=request)
                if kind == "employer":
                    host = request.url.host
                    category = ("detail" if host in {"api.lever.co", "api.eu.lever.co", "api.smartrecruiters.com"}
                                else "form" if host in {"jobs.lever.co", "jobs.eu.lever.co", "jobs.smartrecruiters.com"}
                                else None)
                    if category is None or employer_steps[category] >= (3 if category == "detail" else 2):
                        raise httpx.RequestError("isolated employer scope held", request=request)
                    employer_steps[category] += 1
                physical[kind] += 1
                if kind == "index" and request.url.path == "/v1/jobs":
                    list_attempted = True
            return check

        def observe_charge(response):
            nonlocal provider_charge
            if response.request.url.path == "/v1/jobs":
                value = response.headers.get("X-Data-Records-Charged", "")
                if re.fullmatch(r"0|[1-9][0-9]{0,8}", value):
                    provider_charge = int(value)

        if private_us_once:
            client_hcl.event_hooks["request"].append(charge("index", 3))
            client_hcl.event_hooks["response"].append(observe_charge)
            client_ats.event_hooks["request"].append(charge("employer", 5))
        try:
            if eu_brief is not None:
                private_rows = [] if private_requested else None
                report = _run_dual_region_rehearsal(
                    repository=repo, directory=tmp_dir, us_brief=us_brief, eu_brief=eu_brief,
                    hcl_client=client_hcl, ats_client=client_ats, api_key=key, now=current,
                    max_records=safe_max_records, max_employer_requests=safe_max_employer,
                    check_application_forms=check_application_forms,
                    ashby_review_boards=approved_ashby,
                    accept_ashby_publication=accept_ashby_publication,
                    private_rows=private_rows,
                )
                encrypted = None
                if private_rows:
                    encrypted = seal_private_link_report(
                        private_report_recipient, tuple(private_rows), run_id=private_report_run_id, attempt=private_report_attempt,
                    )
                if output is not None:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                if encrypted is not None:
                    # Exclusive ciphertext-only local output. No temp plaintext
                    # report, overwrite, or partial artifact on error.
                    created = False
                    try:
                        descriptor = os.open(private_report_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        created = True
                        with os.fdopen(descriptor, "wb") as stream:
                            stream.write(encrypted)
                    except OSError:
                        if created:
                            private_report_output.unlink(missing_ok=True)
                        raise ValueError("private link report rejected") from None
                return report
            discovery = HeadcountLabsDiscovery(
                client_hcl,
                store,
                api_key=key,
                enabled=True,
                monthly_record_cap=MONTHLY_RECORD_CAP,
                max_records_per_run=safe_max_records,
                max_requests_per_run=3 if private_us_once else 12,
                us_brief=us_brief,
            )
            try:
                month_used = discovery._preflight_usage(current)
            except HeadcountLabsStopError as exc:
                if private_us_once:
                    return {"mode": "headcountlabs_private_us_form_once", "status": "held",
                            "production_writes": False, "api_requests_sent": physical["index"],
                            "api_records_consumed": 0,
                            "raw_indexed_records": 0, "provider_records_charged": 0, "list_attempted": False,
                            "employer_requests_sent": physical["employer"],
                            "detail_requests_sent": 0, "form_requests_sent": 0,
                            "form_capable_leads": 0,
                            "prefilter_counts": dict.fromkeys(PRIVATE_US_PREFILTER_KEYS, 0),
                            "detail_counts": dict.fromkeys(PRIVATE_US_DETAIL_KEYS, 0),
                            "form_outcomes": dict.fromkeys(PRIVATE_US_FORM_KEYS, 0),
                            "private_report_rows": 0, "private_report_status": "withheld"}
                return {
                    "mode": "headcountlabs_live_job_check",
                    "status": "stopped",
                    "reason": exc.reason,
                    "http_status": exc.http_status,
                    "error": str(exc),
                    "production_writes": False,
                    "api_requests_sent": discovery._requests_sent,
                    "api_records_consumed": discovery._records_consumed,
                    "employer_requests_sent": 0,
                }

            remaining_records = min(safe_max_records, max(MONTHLY_RECORD_CAP - month_used, 0))
            provider_counts: dict[str, int] = {}
            collected_leads: list[HeadcountLabsLead] = []
            stop_reason: str | None = None
            stop_http: int | None = None
            stop_detail: str | None = None

            # Exercise the actual production role/country filter, not an
            # unsupported source+title_advanced count. The provider explicitly
            # rejects that combination unless it is company/job scoped.
            params: dict[str, Any] = {
                "country": "US",
                "work_arrangement": "remote",
                "currentness": "current",
                "stale": "false",
                # Match the normal new-scope discovery query for this bounded
                # form proof. A posting-only lead can have an employer-confirmed
                # apply URL; the index hint is not approval or freshness evidence.
                **({} if private_us_once else {"has_application_url": "true"}),
                "title_advanced": title_expr,
                "posted_since": posted_since,
            }
            if remaining_records >= 1 and month_used < MONTHLY_RECORD_CAP:
                try:
                    count_body, month_used = discovery._request_json(
                        "/v1/jobs/count", params=params, now=current,
                        expect_records=False, known_used=month_used,
                    )
                    cnt = count_body.get("count")
                    if type(cnt) is not int or cnt < 0:
                        raise HeadcountLabsStopError("malformed_response", "Headcount count was invalid")
                    provider_counts["all_sources"] = cnt
                    # Count responses may advance the provider usage floor.
                    # Recompute the authorized record allowance before HTTP,
                    # rather than relying on the earlier preflight snapshot.
                    remaining_records = min(remaining_records, max(MONTHLY_RECORD_CAP - month_used, 0))
                    if remaining_records == 0:
                        raise HeadcountLabsStopError("quota_exhausted", "Headcount monthly record cap reached after count")
                    if cnt > 0:
                        list_limit = min(remaining_records, cnt)
                        charged_before = discovery._records_consumed
                        list_body, month_used = discovery._request_json(
                            "/v1/jobs",
                            params={**params, "sort": "updated", "limit": list_limit},
                            now=current, expect_records=True, known_used=month_used,
                        )
                        items = list_body.get("data")
                        if private_us_once:
                            raw_records = len(items) if isinstance(items, list) else None
                            if raw_records is None or provider_charge != raw_records:
                                raise HeadcountLabsStopError("malformed_response", "Unconfirmed record accounting")
                        if (not isinstance(items, list) or len(items) > list_limit
                                or discovery._records_consumed - charged_before > list_limit):
                            raise HeadcountLabsStopError("malformed_response", "Headcount returned a list beyond the reviewed record allowance")
                        for rec in items:
                            if isinstance(rec, dict):
                                collected_leads.append(extract_headcountlabs_lead(
                                    rec, region="us", allowed_countries={"US"}, brief=us_brief,
                                ))
                except HeadcountLabsStopError as exc:
                    stop_reason = exc.reason
                    stop_http = exc.http_status
                    stop_detail = str(exc)

            private_selected = {}
            private_negatives = []
            prefilter_counts = dict.fromkeys(PRIVATE_US_PREFILTER_KEYS, 0)
            eligible_private_leads = []
            if private_us_once:
                if stop_reason:
                    prefilter_counts = None if list_attempted and raw_records is None else prefilter_counts
                    if prefilter_counts is not None:
                        prefilter_counts["unprocessed"] = raw_records if list_attempted else 0
                else:
                    prefilter_counts["malformed_row"] = (raw_records if list_attempted else 0) - len(collected_leads)
                    eligible_private_leads = _private_form_capable_leads(collected_leads, prefilter_counts)
            routing = verify_and_route_leads(
                eligible_private_leads if private_us_once else collected_leads,
                repository=repo,
                brief=us_brief,
                now=current,
                client=client_ats,
                max_employer_requests=safe_max_employer,
                destination=tmp_dir / "review_batch_1.csv",
                idempotency_key="hcl-live-check-1",
                check_application_forms=check_application_forms,
                ashby_review_state=AshbyBoardReviewState() if approved_ashby else None,
                ashby_review_boards=approved_ashby,
                accept_ashby_publication=accept_ashby_publication,
                _capture_private_selected=(lambda candidate: private_selected.__setitem__(candidate.job_id, candidate))
                    if private_us_once else None,
                _capture_private_negative=private_negatives.append if private_us_once else None,
                _capture_private_stale=private_negatives.append if private_us_once else None,
                _private_form_scope=private_us_once,
            )
            if private_us_once:
                # Separate actual list size from the provider's confirmed charge,
                # never substitute a fallback estimate for an unknown billed count.
                accounted = (max(raw_records, provider_charge) if raw_records is not None
                             and provider_charge is not None else None) if list_attempted else 0
                # Strictly positive, independently observed exact forms only.
                # Any unknown provider/transport outcome withholds ciphertext.
                unknown = bool(stop_reason or any(
                    job["verification_status"] in {"network_error", "provider_error", "malformed_response", "rate_limited"}
                    or job["verification_status"].startswith("form_http_") for job in routing["jobs"]
                ) or any(label in {"form_request_held", "form_rate_limited"} or label.startswith("form_http_")
                         for label in routing["application_proofs"].values()))
                private_negatives.extend(
                    _PrivateNegativeScope(candidate.provider, candidate.board, candidate.posting)
                    for candidate in private_selected.values() if candidate.form_status == "form_closed_signal"
                )
                rows = []
                selected_evidence = None
                if not unknown:
                    for candidate in private_selected.values():
                        if any(negative.matches(candidate) for negative in private_negatives):
                            continue
                        row = candidate.row("us")
                        if row is not None and row.application_form_visible and row.disposition == "employer_verified":
                            if candidate.delivery_evidence is None:
                                unknown = True
                                break
                            rows.append(row)
                            selected_evidence = candidate.delivery_evidence
                            break
                if rows and selected_evidence:
                    envelope = seal_private_link_report(private_report_recipient, tuple(rows),
                        run_id=private_report_run_id, attempt=private_report_attempt)
                    delivery_envelope = seal_private_delivery_evidence(
                        private_report_recipient, selected_evidence, run_id=private_report_run_id,
                        attempt=private_report_attempt, head_sha=os.environ["GITHUB_SHA"],
                    )
                    created = []
                    try:
                        for path, payload in ((private_report_output, envelope),
                                              (private_delivery_evidence_output, delivery_envelope)):
                            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                            created.append(path)
                            with os.fdopen(descriptor, "wb") as stream:
                                stream.write(payload)
                    except OSError:
                        for path in created:
                            path.unlink(missing_ok=True)
                        raise ValueError("private delivery evidence rejected") from None
                return {
                    "mode": "headcountlabs_private_us_form_once",
                    "status": "held" if unknown else "complete",
                    "production_writes": False,
                    "api_requests_sent": physical["index"],
                    "api_records_consumed": accounted,
                    "raw_indexed_records": raw_records if list_attempted else 0,
                    "provider_records_charged": provider_charge if list_attempted else 0,
                    "list_attempted": list_attempted,
                    "employer_requests_sent": physical["employer"],
                    "detail_requests_sent": employer_steps["detail"],
                    "form_requests_sent": employer_steps["form"],
                    "form_capable_leads": len(eligible_private_leads),
                    "prefilter_counts": prefilter_counts,
                    "detail_counts": _private_detail_partition(routing),
                    "form_outcomes": _private_form_partition(routing, employer_steps["form"]),
                    "private_report_rows": len(rows),
                    "private_report_status": "sealed" if rows else "withheld",
                }

            # Repeat control: replay exact same verified job IDs through a second Review prepare.
            repeat_selected = 0
            if routing["selected_job_ids"]:
                replay_ids = tuple(routing["selected_job_ids"])
                batch_store = DailyBatchStore(repo)
                with repo.connect() as conn:
                    row = conn.execute(
                        "SELECT batch_id FROM daily_batches WHERE client_id=? ORDER BY assembled_at DESC LIMIT 1",
                        (us_brief.client_id,),
                    ).fetchone()
                if row is not None:
                    from job_scout.orchestration.daily_batch import finalize_daily_batch

                    finalize_daily_batch(repository=repo, batch_id=row["batch_id"])
                replay_res = prepare_daily_batch(
                    repository=repo,
                    request=DailyBatchRequest(
                        client_id=us_brief.client_id,
                        destination=str(tmp_dir / "review_batch_1.csv"),
                        idempotency_key="hcl-live-check-2",
                        requested_quota=max(len(replay_ids), 1),
                        include_needs_review=False,
                        max_jobs_per_employer_per_batch=us_brief.delivery_policy.max_jobs_per_employer_per_batch,
                        employer_cooldown_days=us_brief.delivery_policy.employer_cooldown_days,
                        max_posting_age_hours=MAX_AGE_HOURS,
                        unknown_posting_age_policy="reject",
                        freshness_evaluated_at=current,
                        evidence_scope_id="headcountlabs-job-verify",
                        evaluation_id="hcl-live-check-2",
                        candidate_job_ids=replay_ids,
                        evidence_sha256=batch_store.evidence_digest(us_brief.client_id, replay_ids),
                        ashby_publication_proofs=tuple(
                            proof for proof in (batch_store.get(row["batch_id"]).request.ashby_publication_proofs or ())
                            if proof.job_id in replay_ids
                        ) if accept_ashby_publication and row is not None else None,
                    ),
                )
                repeat_selected = len(replay_res.items)

            # Negative controls (offline mock transport — 0 external requests): closed, stale, wrong-region.
            def ctrl_handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/9001"):
                    return httpx.Response(404)
                if request.url.path.endswith("/9002"):
                    return httpx.Response(
                        200,
                        json={
                            "id": 9002,
                            "title": "Software Engineer",
                            "absolute_url": "https://job-boards.greenhouse.io/ctrl/jobs/9002",
                            "location": {"name": "Remote, United States"},
                            "content": "<p>Remote software engineer role</p>",
                            "first_published": (current - timedelta(hours=120)).isoformat(),
                        },
                    )
                if request.url.path.endswith("/9003"):
                    return httpx.Response(
                        200,
                        json={
                            "id": 9003,
                            "title": "Software Engineer",
                            "absolute_url": "https://job-boards.greenhouse.io/ctrl/jobs/9003",
                            "location": {"name": "Remote, United Kingdom"},
                            "content": "<p>Remote software engineer role in UK</p>",
                            "first_published": (current - timedelta(hours=6)).isoformat(),
                        },
                    )
                return httpx.Response(404)

            with httpx.Client(transport=httpx.MockTransport(ctrl_handler)) as ctrl_client:
                controls = verify_and_route_leads(
                    [
                        _make_control_lead("ctrl-closed", "https://job-boards.greenhouse.io/ctrl/jobs/9001", "greenhouse"),
                        _make_control_lead("ctrl-stale", "https://job-boards.greenhouse.io/ctrl/jobs/9002", "greenhouse"),
                        _make_control_lead("ctrl-region", "https://job-boards.greenhouse.io/ctrl/jobs/9003", "greenhouse"),
                    ],
                    repository=repo,
                    brief=us_brief,
                    now=current,
                    client=ctrl_client,
                    max_employer_requests=5,
                    destination=tmp_dir / "review_controls.csv",
                    idempotency_key="hcl-controls",
                )

            ashby_interrupted = bool(approved_ashby and any(
                job["source"] == "ashby" and (
                    job["verification_status"] in {"rate_limited", "network_error", "provider_error", "malformed_response"}
                    or job["verification_status"].startswith("form_http_")
                ) for job in routing["jobs"]
            ))
            report: dict[str, Any] = {
                "mode": "headcountlabs_live_job_check",
                "status": (("partial" if collected_leads else "stopped") if stop_reason
                           else "partial" if ashby_interrupted else "success"),
                "stop_reason": stop_reason or ("employer_verification_incomplete" if ashby_interrupted else None),
                "stop_http_status": stop_http,
                "stop_detail": stop_detail,
                "production_writes": False,
                "attribution": HEADCOUNTLABS_ATTRIBUTION,
                "api_requests_sent": discovery._requests_sent,
                "api_records_consumed": discovery._records_consumed,
                "monthly_records_used": month_used,
                "monthly_record_cap": MONTHLY_RECORD_CAP,
                "provider_counts_us_remote_software": provider_counts,
                "employer_requests_sent": routing["employer_requests_sent"],
                "raw_indexed_leads": len(collected_leads),
                "verified_at_employer": routing["verified_at_employer"],
                "eligible_review_count": routing["selected_for_review"],
                **({"ashby_employer_review_count": routing["ashby_employer_review_count"]} if approved_ashby else {}),
                **({"ashby_publication_verified_count": routing["ashby_publication_verified_count"]}
                   if accept_ashby_publication else {}),
                "repeat_control_selected": repeat_selected,
                "deferred_counts": routing["deferred_counts"],
                "dispositions": routing["dispositions"],
                "negative_controls": {
                    "selected_for_review": controls["selected_for_review"],
                    "dispositions": controls["dispositions"],
                },
                **({"application_proofs": routing["application_proofs"]} if check_application_forms else {}),
                "jobs": routing["jobs"],
            }
            if output is not None:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return report
        finally:
            if own_hcl:
                client_hcl.close()
            if own_ats:
                client_ats.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m job_scout.headcountlabs_verify")
    sub = parser.add_subparsers(dest="command", required=True)
    live = sub.add_parser("verify-live")
    live.add_argument("--private-us-once", action="store_true")
    live.add_argument("--private-delivery-evidence-output", type=Path, default=None)
    live.add_argument("--max-records", type=int, default=25)
    live.add_argument("--max-employer-requests", type=int, default=15)
    live.add_argument("--output", type=Path, default=None)
    live.add_argument("--private-report-recipient", default=None, help="Optional per-run recipient public key for isolated dual rehearsal")
    live.add_argument("--private-report-output", type=Path, default=None, help="Local ciphertext-only report output; requires recipient")
    live.add_argument("--europe-rehearsal-countries", metavar="DE,PL,GB", default=None,
                      help="Explicit European ISO codes for a bounded disposable dual-region rehearsal")
    live.add_argument("--accept-ashby-publication", action="store_true",
                      help="Opt-in disposable Ashby publication date and exact application proof")
    live.add_argument("--ashby-review-board", action="append", default=[], metavar="BOARD",
                      help="Explicit approved Ashby board to check for uncertain Review (up to three)")
    live.add_argument("--check-application-forms", action="store_true",
                      help="Optional exact ATS application controls; shares employer request limit")
    for provider in ("workable", "gem", "pinpoint", "teamtailor", "breezy", "personio"):
        private = sub.add_parser(
            f"review-{provider}-exact", help=f"Inspect one approved exact {provider} posting for private Review",
        )
        private.add_argument("--database", type=Path, required=True)
        private.add_argument("--client-id", required=True)
        private.add_argument("--profile-id", required=True)
        private.add_argument("--posting-url", required=True)
    args = parser.parse_args(argv)
    if args.command == "review-workable-exact":
        from job_scout.workable_private_review import run_manual_workable_review

        report = run_manual_workable_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    if args.command == "review-gem-exact":
        from job_scout.gem_private_review import run_manual_gem_review

        report = run_manual_gem_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    if args.command == "review-pinpoint-exact":
        from job_scout.pinpoint_private_review import run_manual_pinpoint_review

        report = run_manual_pinpoint_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    if args.command == "review-teamtailor-exact":
        from job_scout.teamtailor_private_review import run_manual_teamtailor_review

        report = run_manual_teamtailor_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    if args.command == "review-personio-exact":
        from job_scout.personio_private_review import run_manual_personio_review

        report = run_manual_personio_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    if args.command == "review-breezy-exact":
        from job_scout.breezy_private_review import run_manual_breezy_review

        report = run_manual_breezy_review(
            database=args.database, client_id=args.client_id, profile_id=args.profile_id,
            posting_url=args.posting_url,
        )
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "unavailable" else 2
    private_requested = args.private_report_recipient is not None or args.private_report_output is not None
    private_context = {}
    if private_requested:
        try:
            run_id, attempt = private_report_workflow_context(os.environ, us_once=args.private_us_once)
            private_context = {"private_report_recipient": args.private_report_recipient,
                               "private_report_output": args.private_report_output,
                               "private_report_run_id": run_id, "private_report_attempt": attempt}
        except ValueError:
            print("Private link report rejected.", file=sys.stderr)
            return 2
    try:
        report = run_live_job_level_check(
            private_us_once=args.private_us_once,
            private_delivery_evidence_output=args.private_delivery_evidence_output,
            max_records=args.max_records,
            max_employer_requests=args.max_employer_requests,
            output=args.output,
            check_application_forms=args.check_application_forms,
            ashby_review_boards=args.ashby_review_board,
            accept_ashby_publication=args.accept_ashby_publication,
            europe_rehearsal_countries=(args.europe_rehearsal_countries.split(",")
                                        if args.europe_rehearsal_countries is not None else None),
            **private_context,
        )
    except Exception:  # Private path never emits raw provider/local exceptions.
        if not private_requested:
            raise
        print("Private link report rejected.", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
