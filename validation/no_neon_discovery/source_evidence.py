"""Bind existing JobSift verification to board-yield evidence, never to delivery."""

from collections.abc import Iterable, Mapping

from job_scout.domain.models import Job, MatchDecision, SearchBrief, UnknownEligibilityPolicy
from job_scout.history import source_identity
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import (
    OriginalPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.provider_delivery_policy import known_duplicate_or_stale_posting
from validation.no_neon_discovery.board_history import VerifiedJobEvidence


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
            or job.apply_url is None or job.apply_url.scheme != "https"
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
