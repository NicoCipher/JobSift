"""Bind existing JobSift verification to board-yield evidence, never to delivery."""

from collections.abc import Iterable, Mapping

from job_scout.application_proof import _exact
from job_scout.domain.models import Job, MatchDecision, SearchBrief, UnknownEligibilityPolicy
from job_scout.history import source_identity
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import (
    OriginalPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.private_link_report import private_report_url_allowed
from job_scout.provider_delivery_policy import known_duplicate_or_stale_posting
from validation.no_neon_discovery.board_history import VerifiedJobEvidence


def _bound_application(job: Job) -> bool:
    """An open signal cannot authorize a different tenant, vacancy or application."""
    if job.apply_url is None or job.apply_url.scheme != "https":
        return False
    canonical, application = str(job.canonical_url), str(job.apply_url)
    expected = (job.source, job.source_board_id, job.source_job_id)
    if any(
        not private_report_url_allowed(job.source, url) or source_identity(url) != expected
        for url in (canonical, application)
    ):
        return False
    # Requisition IDs may recur across different Workday external paths.
    # Compare only supplied links. Never construct a URL to fetch or publish.
    if job.source == "workday":
        return application.rstrip("/").removesuffix("/apply") == canonical.rstrip("/")
    if job.source == "greenhouse":
        return application == canonical
    return _exact(job, application)


def verified_board_yield(
    board_identity: str, jobs: Iterable[Job], brief: SearchBrief, *,
    now, proofs: Mapping[str, OriginalPublicationProof], accepting_jobs: set[str],
) -> tuple[VerifiedJobEvidence, ...]:
    """Credit only exact, open, strict matches with independent first-posting evidence.

    The open identities and publication proofs come from an upstream verifier,
    never from the presence of a listing or an advertised feed date.
    """
    if now.utcoffset() is None:
        raise ValueError("board verification requires an explicit timezone")
    candidates = {}
    conflicts = set()
    for job in jobs:
        source, board, posting = source_identity(str(job.canonical_url))
        if (
            source != job.source or board is None or not posting
            or f"{source}:{board}".casefold() != board_identity.casefold()
            or board.casefold() != job.source_board_id.casefold()
        ):
            continue
        # URL identity is stable for this board, even if a collector's normalized ID changes.
        previous = candidates.setdefault(posting, job)
        if previous != job:
            conflicts.add(posting)
    records = []
    for posting, job in sorted(candidates.items()):
        proof = proofs.get(job.id)
        if (
            posting in conflicts or job.id not in accepting_jobs
            or not _bound_application(job)
            or job.raw_metadata.get("review_only") is True
            or known_duplicate_or_stale_posting(job.source, job.source_board_id, posting)
            or delivery_posting_freshness_disposition(
                job=job, proof=proof, require_original_proof=True, max_age_hours=72,
                unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
            ) is not None
            or match_job(job, brief).decision is not MatchDecision.STRONG_MATCH
        ):
            continue
        assert proof is not None  # the shared freshness gate requires a bound proof
        records.append(VerifiedJobEvidence(posting, proof.original_at))
    return tuple(records)
