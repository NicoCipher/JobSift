"""Single 12-provider sourcing flow: discover, check, verify, then hand off verified jobs only.

Reuses `run_combined_review`, `BoardHistory`, `match_job`,
`delivery_posting_freshness_disposition`, `NeedsReviewStore`, and
`prepare_daily_batch` without loosening any 72-hour, open-role, software,
US/Europe remote, or direct employer-link rule. Rippling and BambooHR are
excluded at every boundary.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from job_scout.domain.daily_batch import DailyBatchRequest, DailyBatchResult
from job_scout.domain.models import (
    Job,
    MatchDecision,
    SearchBrief,
    UnknownEligibilityPolicy,
)
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import (
    OriginalPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.provider_delivery_policy import known_duplicate_or_stale_posting
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.needs_review import (
    NeedsReviewStore,
    canonical_lead_key,
    clean_review_url,
)
from job_scout.storage.sqlite import SQLiteRepository
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.known_board_review import run_combined_review
from validation.no_neon_discovery.provider_routing import (
    ALL_PROVIDERS,
    EXCLUDED_PROVIDERS,
)
from validation.no_neon_discovery.source_routes import existing_readers

_WORKDAY_HOST = re.compile(r"^[a-z0-9][a-z0-9-]*\.wd\d+\.myworkdayjobs\.com$")
_PERSONIO_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.jobs\.personio\.(?:de|com)$")
_TEAMTAILOR_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.teamtailor\.com$")
_RECRUITEE_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.recruitee\.com$")
_PINPOINT_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.pinpointhq\.com$")
_BREEZY_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.breezy\.hr$")
_WORKABLE_PATH = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/j/[A-Za-z0-9]{4,32}(?:/apply)?/?$")
_GEM_PATH = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/[A-Za-z0-9_-]{1,200}(?:/apply)?/?$")


@dataclass(frozen=True)
class CandidateVerificationInput:
    jobs: tuple[Job, ...]
    proofs: Mapping[str, OriginalPublicationProof]
    accepting_jobs: frozenset[str]


def is_direct_provider_url(provider: str, board_id: str, url: str) -> bool:
    """Confirm an apply/posting URL is HTTPS and hosted on the matching agreed ATS board."""
    if provider in EXCLUDED_PROVIDERS or provider not in ALL_PROVIDERS:
        return False
    cleaned = clean_review_url(url)
    if cleaned is None:
        return False
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").casefold()
    path = parsed.path
    parts = [part for part in path.split("/") if part]
    board_cf = board_id.casefold()

    if provider == "greenhouse":
        return (
            host in {"job-boards.greenhouse.io", "boards.greenhouse.io"}
            and len(parts) >= 3
            and parts[0].casefold() == board_cf
            and parts[1] == "jobs"
        )
    if provider == "ashby":
        return (
            host == "jobs.ashbyhq.com"
            and len(parts) in {2, 3}
            and parts[0].casefold() == board_cf
            and (len(parts) == 2 or parts[2] == "application")
        )
    if provider == "lever":
        if ":" in board_cf:
            instance, site = board_cf.split(":", 1)
        else:
            instance, site = "global", board_cf
        expected_host = "jobs.lever.co" if instance == "global" else "jobs.eu.lever.co" if instance == "eu" else ""
        return (
            bool(expected_host)
            and host == expected_host
            and len(parts) in {2, 3}
            and parts[0].casefold() == site
            and (len(parts) == 2 or parts[2] == "apply")
        )
    if provider == "smartrecruiters":
        return (
            host == "jobs.smartrecruiters.com"
            and len(parts) in {2, 3}
            and parts[0].casefold() == board_cf
            and (len(parts) == 2 or parts[2] == "apply")
        )
    if provider == "workday":
        wd_parts = board_cf.split(":", 2)
        expected_host = wd_parts[0]
        expected_site = wd_parts[2] if len(wd_parts) == 3 else None
        site_match = True
        if expected_site:
            offset = 1 if parts and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", parts[0].casefold()) else 0
            site_match = len(parts) >= offset + 4 and parts[offset].casefold() == expected_site and parts[offset + 1] == "job"
        return bool(_WORKDAY_HOST.fullmatch(host)) and host == expected_host and site_match and "/job/" in path
    if provider == "workable":
        match = _WORKABLE_PATH.fullmatch(path)
        return host == "apply.workable.com" and match is not None and match[1].casefold() == board_cf
    if provider == "personio":
        return (
            bool(_PERSONIO_HOST.fullmatch(host))
            and (host == board_cf or host.split(".", 1)[0] == board_cf)
            and path.startswith("/job/")
        )
    if provider == "teamtailor":
        return (
            bool(_TEAMTAILOR_HOST.fullmatch(host))
            and (host == board_cf or host.split(".", 1)[0] == board_cf)
            and path.startswith("/jobs/")
        )
    if provider == "recruitee":
        allowed_host = host == "careers.tellent.com" or bool(_RECRUITEE_HOST.fullmatch(host))
        board_match = host == board_cf or host.split(".", 1)[0] == board_cf
        return allowed_host and board_match and ("/o/" in path)
    if provider == "pinpoint":
        return (
            bool(_PINPOINT_HOST.fullmatch(host))
            and (host == board_cf or host.split(".", 1)[0] == board_cf)
            and path.startswith("/en/postings/")
        )
    if provider == "breezy":
        return (
            bool(_BREEZY_HOST.fullmatch(host))
            and (host == board_cf or host.split(".", 1)[0] == board_cf)
            and path.startswith("/p/")
        )
    if provider == "gem":
        match = _GEM_PATH.fullmatch(path)
        return host == "jobs.gem.com" and match is not None and match[1].casefold() == board_cf
    return False


def verify_candidate_job(
    job: Job,
    brief: SearchBrief,
    *,
    now: datetime,
    proof: OriginalPublicationProof | None,
    accepting_jobs: frozenset[str] | set[str],
) -> tuple[bool, str | None, Any]:
    """Run every strict gate without loosening any eligibility rule.

    Returns `(verified, hold_reason, match_result)`.
    """
    if job.source in EXCLUDED_PROVIDERS or job.source not in ALL_PROVIDERS:
        return False, "excluded_provider", None
    if job.raw_metadata.get("review_only") is True:
        return False, "marked_review_only", None
    if job.id not in accepting_jobs:
        return False, "role_not_confirmed_open", None
    if job.apply_url is None or not is_direct_provider_url(
        job.source, job.source_board_id, str(job.apply_url)
    ):
        return False, "invalid_direct_apply_link", None
    if known_duplicate_or_stale_posting(job.source, job.source_board_id, job.source_job_id):
        return False, "known_duplicate_or_stale_posting", None

    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH:
        return False, f"match_{match.decision.value}", match

    freshness = delivery_posting_freshness_disposition(
        job=job,
        proof=proof,
        require_original_proof=True,
        max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT,
        evaluated_at=now,
    )
    if freshness is not None:
        return False, freshness, match

    assert proof is not None
    return True, None, match


def _review_row_from_job(job: Job, board_identity: str, reason: str, now: datetime) -> dict[str, object] | None:
    if job.source in EXCLUDED_PROVIDERS or job.source not in ALL_PROVIDERS:
        return None
    canonical = clean_review_url(str(job.canonical_url))
    if canonical is None:
        return None
    posting_signal = None
    if job.posted_at is not None:
        stamp = job.posted_at.replace(tzinfo=job.posted_at.tzinfo or UTC).astimezone(UTC)
        if stamp <= now:
            posting_signal = stamp.isoformat()
    return {
        "id": canonical_lead_key(job.source, canonical),
        "provider": job.source,
        "board": board_identity,
        "title": job.title,
        "url": canonical,
        "posting_signal": posting_signal,
        "first_seen_at": now.isoformat(),
        "last_seen_at": now.isoformat(),
        "review_reason": reason,
        "delivery_disposition": "unverified_review_only",
        "delivery_eligible": False,
        "first_publication_verified": False,
        "status": "needs_review",
    }


def run_unified_12_ats_flow(
    *,
    board_history: BoardHistory,
    repository: SQLiteRepository,
    needs_review_store: NeedsReviewStore,
    owner_id: str,
    registry_path: Path,
    brief: SearchBrief,
    now: datetime,
    run: str,
    client_id: str,
    destination: str,
    requested_quota: int,
    destination_id: str | None = None,
    destination_config_sha256: str | None = None,
    enabled: Iterable[str] = ALL_PROVIDERS,
    request_budget: int | None = None,
    board_urls: tuple[str, ...] = (),
    employer_pages: tuple[Any, ...] = (),
    http: Any = None,
    make_readers: Callable[..., Any] = existing_readers,
    verification_provider: Callable[[str, dict[str, Any]], CandidateVerificationInput] | None = None,
) -> dict[str, Any]:
    """Run all 4 stages in one flow: discover -> check -> verify -> hand off verified jobs only."""
    if now.utcoffset() is None:
        raise ValueError("unified flow requires an explicit timezone")
    now = now.astimezone(UTC)
    enabled_set = frozenset(enabled)
    if not enabled_set or enabled_set & EXCLUDED_PROVIDERS or not enabled_set <= ALL_PROVIDERS:
        raise ValueError("enabled providers must be a non-empty subset of the 12 agreed ATS providers")

    # Stage 1 & 2: Discover new boards and check known + discovered boards in one cycle.
    combined = run_combined_review(
        board_history,
        registry_path=registry_path,
        brief=brief,
        now=now,
        run=run,
        enabled=enabled_set,
        request_budget=request_budget,
        board_urls=board_urls,
        employer_pages=employer_pages,
        http=http,
        make_readers=make_readers,
    )

    # Stage 3: Strictly verify actual jobs; hold unverified valid HTTPS leads in NeedsReviewStore.
    verified: list[tuple[Job, OriginalPublicationProof, Any]] = []
    review_items: list[dict[str, object]] = []
    provider_statuses: dict[str, str] = {}
    rejected_reasons: Counter[str] = Counter()

    for board_row in combined["boards"]:
        identity = str(board_row["board"])
        source = identity.split(":", 1)[0].casefold()
        provider_statuses[identity] = str(board_row.get("status") or "unknown")
        if source in EXCLUDED_PROVIDERS or source not in ALL_PROVIDERS:
            rejected_reasons["excluded_provider"] += 1
            continue

        for raw_lead in board_row.get("review_only") or ():
            if isinstance(raw_lead, dict):
                review_items.append({**raw_lead, "provider": source, "board": identity})

        if verification_provider is None or board_row.get("status") != "success":
            continue

        supplied = verification_provider(identity, board_row)
        for job in supplied.jobs:
            proof = supplied.proofs.get(job.id)
            ok, reason, match = verify_candidate_job(
                job,
                brief,
                now=now,
                proof=proof,
                accepting_jobs=supplied.accepting_jobs,
            )
            if ok:
                assert proof is not None and match is not None
                verified.append((job, proof, match))
            else:
                assert reason is not None
                rejected_reasons[reason] += 1
                if reason not in {"excluded_provider", "invalid_direct_apply_link"}:
                    held = _review_row_from_job(job, identity, reason, now)
                    if held is not None:
                        review_items.append(held)

    review_snapshot: dict[str, object] = {
        "version": 1,
        "mode": "unified_12_ats_flow",
        "observed_at": now.isoformat(),
        "review_only": True,
        "links_published": 0,
        "provider_statuses": provider_statuses,
        "items": review_items,
    }
    needs_review_receipt = needs_review_store.record_snapshot(
        owner_id, run, review_snapshot, now=now
    )

    # Stage 4: Hand ONLY strictly verified jobs to the existing delivery batch path.
    verified_by_id: dict[str, tuple[Job, OriginalPublicationProof, Any]] = {}
    for job, proof, match in verified:
        if job.id not in verified_by_id:
            repository.upsert_job(job)
            repository.save_match(match)
            verified_by_id[job.id] = (job, proof, match)

    candidate_job_ids = tuple(sorted(verified_by_id))
    verified_proofs = tuple(verified_by_id[job_id][1] for job_id in candidate_job_ids)
    batch_store = DailyBatchStore(repository)
    from job_scout.orchestration.daily_batch import prepare_daily_batch

    batch: DailyBatchResult = prepare_daily_batch(
        repository=repository,
        request=DailyBatchRequest(
            client_id=client_id,
            destination=destination,
            destination_id=destination_id,
            destination_config_sha256=destination_config_sha256,
            idempotency_key=run,
            requested_quota=requested_quota,
            include_needs_review=False,
            max_posting_age_hours=72,
            unknown_posting_age_policy=UnknownEligibilityPolicy.REJECT,
            freshness_evaluated_at=now,
            evidence_scope_id=f"unified:{run}",
            evaluation_id=f"eval:{run}",
            candidate_job_ids=candidate_job_ids,
            evidence_sha256=batch_store.evidence_digest(client_id, candidate_job_ids),
            original_publication_proofs=verified_proofs,
        ),
    )

    return {
        "mode": "unified_12_ats_flow",
        "combined_review": combined,
        "needs_review_receipt": needs_review_receipt,
        "verified_count": len(verified_by_id),
        "held_to_review_count": len(review_items),
        "rejected_reasons": dict(sorted(rejected_reasons.items())),
        "batch": batch,
        "delivery_selected_job_ids": tuple(item.representative_job_id for item in batch.items),
    }
