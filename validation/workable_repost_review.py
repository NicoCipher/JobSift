"""Opt-in, review-only check for a supplied pair of Workable postings.

This is not a matcher or suppression rule. A historical item hash authenticates
a supplied snapshot; it does not let us reconstruct an overwritten snapshot.
"""

from datetime import datetime, timedelta
from typing import Literal

from job_scout.dedupe.resolver import DEDUPE_VERSION, delivery_keys
from job_scout.delivery_destinations import ClientSheetDestination
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.storage.daily_batches import posting_evidence

ReviewReason = Literal[
    "insufficient_candidate_evidence",
    "no_prior_snapshot",
    "no_confirmed_receipt",
    "snapshot_does_not_match_receipt",
    "different_posting_evidence",
    "review_exact_repost",
]


def _verified(job: Job, at: datetime) -> bool:
    return (
        job.source == "workable"
        and bool(job.id and job.source_job_id and job.source_board_id and job.employer_id)
        and job.raw_metadata.get("detail_verified") is True
        and job.raw_metadata.get("date_evidence") == "corroborated_created_and_publication_day"
        and job.apply_url is not None
        and job.posted_at is not None
        and job.posted_at.utcoffset() is not None
        and job.posted_at <= at
    )


def assess_workable_repost(
    connection,
    *,
    destination: ClientSheetDestination,
    prior_batch_id: str,
    prior_job: Job | None,
    prior_match: JobMatch | None,
    candidate: Job,
    now: datetime,
) -> ReviewReason:
    """Check only one explicit prior item, using a caller-owned read connection.

    Dispositions apply only to this pair. A non-match is not clearance to
    publish; a review match does not update history or suppress either posting.
    """
    if (
        now.utcoffset() is None
        or not _verified(candidate, now)
        or candidate.posted_at < now - timedelta(hours=72)
    ):
        return "insufficient_candidate_evidence"
    if prior_job is None or prior_match is None:
        return "no_prior_snapshot"
    if (
        not prior_batch_id
        or prior_match.client_id != destination.client_id
        or prior_match.job_id != prior_job.id
    ):
        return "snapshot_does_not_match_receipt"
    if (
        not _verified(prior_job, now)
        or (prior_job.source_board_id, prior_job.employer_id)
        != (candidate.source_board_id, candidate.employer_id)
        or prior_job.id == candidate.id
        or prior_job.source_job_id == candidate.source_job_id
        or candidate.posted_at < prior_job.posted_at
    ):
        return "different_posting_evidence"

    # Batch items retain their immutable evidence hash even if inventory data or
    # group membership changes later. The exact-job export must have been
    # committed by this batch, not a manual mark or previous batch.
    rows = connection.execute(
        """
        SELECT b.delivered_at, b.request_json, i.evidence_sha256, i.matcher_version
        FROM daily_batches b
        JOIN daily_batch_items i ON i.batch_id=b.batch_id
        JOIN exports e ON e.job_id=i.representative_job_id AND e.client_id=b.client_id
          AND e.destination=b.destination AND e.exported_at=b.delivered_at
        JOIN client_sheet_destinations d ON d.client_id=b.client_id
          AND d.destination_id=? AND d.config_sha256=? AND d.status='ready'
        WHERE b.batch_id=? AND b.client_id=? AND b.destination=? AND b.status='delivered'
          AND b.error IS NULL AND b.generation_id IS NOT NULL
          AND b.export_before_sha256 IS NOT NULL AND b.export_after_sha256 IS NOT NULL
          AND b.dedupe_version=? AND i.representative_job_id=?
        LIMIT 2
        """,
        (
            destination.destination_id,
            destination.config_sha256,
            prior_batch_id,
            destination.client_id,
            destination.logical_uri,
            DEDUPE_VERSION,
            prior_job.id,
        ),
    ).fetchall()
    if len(rows) != 1:
        return "no_confirmed_receipt"
    row = rows[0]
    try:
        delivered_at = datetime.fromisoformat(row["delivered_at"])
        request = DailyBatchRequest.model_validate_json(row["request_json"])
    except (TypeError, ValueError):
        return "no_confirmed_receipt"
    if (
        delivered_at.utcoffset() is None
        or not now - timedelta(days=7) <= delivered_at <= now
        or not _verified(prior_job, delivered_at)
        or request.client_id != destination.client_id
        or request.destination != destination.logical_uri
        or request.destination_id != destination.destination_id
        or request.destination_config_sha256 != destination.config_sha256
        or prior_job.id not in request.candidate_job_ids
    ):
        return "no_confirmed_receipt"
    if (
        prior_match.matcher_version != row["matcher_version"]
        or posting_evidence(prior_job, prior_match) != row["evidence_sha256"]
    ):
        return "snapshot_does_not_match_receipt"
    prior_keys = {key for key in delivery_keys(prior_job) if key[0] == DEDUPE_VERSION}
    if not prior_keys.intersection(delivery_keys(candidate)):
        return "different_posting_evidence"
    return "review_exact_repost"
