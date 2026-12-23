"""Teamtailor shadow collector using the native JobSift evidence contract.

Not registered in production. RSS dates, remoteness, and presence are leads, not
proof of original publication, hiring region, or an active direct application.
"""

from collections.abc import Callable
from datetime import datetime

from job_scout.domain.models import CollectionResult, CollectionStatus, Job, SourceTarget
from validation.teamtailor_rss_v1.collect import BoardCapture, collect_board
from validation.teamtailor_rss_v1.review import SeenLead, review_leads

_FAILURES = {
    "invalid_board": CollectionStatus.INVALID_TARGET,
    "network_failure": CollectionStatus.NETWORK_FAILURE,
    "rate_limited": CollectionStatus.RATE_LIMITED,
    "unexpected_response": CollectionStatus.PROVIDER_ERROR,
    "upstream_http_error": CollectionStatus.PROVIDER_ERROR,
}


def collect_for_shadow(
    target: SourceTarget,
    *,
    now: datetime,
    history: tuple[SeenLead, ...] = (),
    fetch: Callable[[str], BoardCapture] = collect_board,
) -> CollectionResult:
    """Produce non-deliverable native lead records for an isolated provider test."""
    if now.utcoffset() is None:
        raise ValueError("Use an explicit observation timezone.")
    captured = fetch(target.board_id)
    if captured.outcome != "collected" or captured.board != target.board_id:
        return CollectionResult(
            source="teamtailor", target=target,
            status=_FAILURES.get(captured.outcome, CollectionStatus.PARSE_FAILURE),
            errors=["Teamtailor public feed did not produce a complete, exact-board result."],
        )
    jobs = []
    for checked in review_leads(captured.leads, history, now=now):
        if checked.disposition in {"previously_seen", "possible_repost", "stale_advertised_date"}:
            continue
        lead = checked.lead
        job_id = f"teamtailor:{captured.board}:{lead.position_id}"
        jobs.append(Job(
            id=job_id, source="teamtailor", source_job_id=lead.position_id,
            source_board_id=captured.board, employer_id=target.employer_id, title=lead.title,
            company=target.company, job_url=lead.listing_url, canonical_url=lead.listing_url,
            posted_at=None, apply_url=None, discovered_at=now, last_seen_at=now,
            content_fingerprint=lead.content_fingerprint or lead.guid,
            raw_metadata={
                "review_only": True,
                "first_publication_verified": False,
                "advertised_at": lead.advertised_at.isoformat() if lead.advertised_at else None,
                "feed_remote_status": lead.remote_status,
                "source_guid": lead.guid,
                "review_reason": checked.disposition,
            },
            discovered_via="public_rss_shadow",
        ))
    return CollectionResult(
        source="teamtailor", target=target, status=CollectionStatus.SUCCESS,
        jobs=jobs, raw_postings_received=len(captured.leads),
    )

