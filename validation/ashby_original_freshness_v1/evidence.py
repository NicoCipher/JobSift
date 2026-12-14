"""Offline-only evidence rules for two investigated Ashby replacement routes.

Neither this module nor its proof assertions is called by live selection or
delivery. The caller must supply independently reviewed, exact-posting facts.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from job_scout.domain.models import Job

SCOPE = frozenset({"apollo", "hightouch-inc"})
MAX_AGE = timedelta(hours=72)
Disposition = Literal["stale_posting", "posting_age_unknown"]


@dataclass(frozen=True)
class ExactDateEvidence:
    board: str
    provider_posting_id: str
    canonical_url: str
    earlier_exact_observation: datetime | None = None
    independently_verified_original: datetime | None = None


def hold_reason(job: Job, evidence: ExactDateEvidence | None, now: datetime) -> Disposition | None:
    if job.source.casefold() != "ashby" or (job.source_board_id or "").casefold() not in SCOPE:
        return None
    if (
        evidence is None
        or (evidence.board, evidence.provider_posting_id, evidence.canonical_url)
        != (job.source_board_id, job.source_job_id, str(job.canonical_url))
        or now.utcoffset() is None
    ):
        return "posting_age_unknown"

    observed = evidence.earlier_exact_observation
    original = evidence.independently_verified_original
    if observed is not None and (observed.utcoffset() is None or observed > now):
        return "posting_age_unknown"
    if observed is not None and observed < now - MAX_AGE:
        # It was already public too long ago. An exact observation is an
        # upper bound on original publish time, never a proof of recent start.
        return "stale_posting"
    if original is None or original.utcoffset() is None or original > now:
        return "posting_age_unknown"
    if observed is not None and original > observed:
        return "posting_age_unknown"
    if original < now - MAX_AGE:
        return "stale_posting"
    return None
