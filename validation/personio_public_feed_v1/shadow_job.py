"""Normalize a saved Personio XML capture without enrolling it in delivery."""

from datetime import datetime

from job_scout.domain.models import CollectionResult, CollectionStatus, Job, SourceTarget
from validation.personio_public_feed_v1.review import personio_feed_url, review_personio_feed


def normalize_shadow_xml(
    target: SourceTarget,
    *,
    tenant: str,
    zone: str,
    response_url: str,
    status: int,
    redirected: bool,
    complete_body: bool,
    observed_at: datetime,
    now: datetime,
    body: bytes,
) -> CollectionResult:
    """Use the native collection contract, but never infer date, remote, or apply evidence."""
    key = f"{tenant}.jobs.personio.{zone}"
    if target.board_id != key or personio_feed_url(tenant, zone) is None:
        return CollectionResult(
            source="personio", target=target, status=CollectionStatus.INVALID_TARGET,
            errors=["Personio capture does not match the exact configured board."],
        )
    if status != 200 or redirected:
        return CollectionResult(
            source="personio", target=target,
            status=CollectionStatus.RATE_LIMITED if status == 429 else CollectionStatus.PROVIDER_ERROR,
            errors=["Personio returned a rate limit or an unexpected HTTP response."],
        )
    leads = review_personio_feed(
        board=tenant, zone=zone, response_url=response_url, status=status,
        redirected=redirected, bounded_complete=complete_body, observed_at=observed_at,
        now=now, body=body,
    )
    if leads is None:
        return CollectionResult(
            source="personio", target=target, status=CollectionStatus.PARSE_FAILURE,
            errors=["Personio capture was not a complete, recent scan of the exact board."],
        )
    jobs = [
        Job(
            id=f"personio:{key}:{lead.position_id}", source="personio",
            source_job_id=lead.position_id, source_board_id=key,
            employer_id=target.employer_id, title=lead.title, company=target.company,
            job_url=lead.listing_url, canonical_url=lead.listing_url,
            discovered_at=observed_at, last_seen_at=observed_at,
            # Listing identity scoped to the exact origin is only a shadow fallback.
            content_fingerprint=f"personio-shadow:{key}:{lead.position_id}",
            raw_metadata={"review_only": True, "first_publication_verified": False},
            discovered_via="public_xml_shadow",
        )
        for lead in leads
    ]
    return CollectionResult(
        source="personio", target=target, status=CollectionStatus.SUCCESS,
        jobs=jobs, raw_postings_received=len(leads),
    )
