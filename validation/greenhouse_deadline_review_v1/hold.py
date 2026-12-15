"""Offline-only contract for a review generation; never an authority issuer."""

from dataclasses import dataclass
from datetime import datetime

from job_scout.domain.models import Job


@dataclass(frozen=True, slots=True)
class ReviewedDeadline:
    """A positive deadline from an independently verified exact detail response.

    Constructing this synthetic record does not authenticate its capture origin.
    Missing/replaced mutable Job.raw_metadata is never a replacement observation.
    """

    job_id: str
    board: str
    posting_id: str
    verified_at: datetime
    deadline: datetime


def deadline_hold(
    job: Job, reviewed: ReviewedDeadline | None, evaluated_at: datetime
) -> str | None:
    """Decide only whether this opted-in candidate has a deadline hold."""
    if job.source != "greenhouse":
        return "deadline_wrong_provider"
    if reviewed is None:
        return "deadline_unknown"
    if (job.id, job.source_board_id, job.source_job_id) != (
        reviewed.job_id, reviewed.board, reviewed.posting_id
    ):
        return "deadline_wrong_identity"
    if any(
        instant.utcoffset() is None
        for instant in (reviewed.verified_at, reviewed.deadline, evaluated_at)
    ) or reviewed.verified_at > evaluated_at:
        return "deadline_invalid_clock"
    if evaluated_at >= reviewed.deadline:
        return "deadline_elapsed"
    return None
