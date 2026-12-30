"""Independent release controls for newly staged ATS inventory."""

import os
from urllib.parse import urlsplit

from job_scout.history import source_identity


def source_publish_allowed(source: str, request) -> bool:
    from job_scout.posting_freshness import MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS

    normalized = source.strip().casefold()
    # Newly promoted providers are still default-deny. The caller must carry a
    # typed proof for this provider, and selection/finalization subsequently
    # binds the exact candidate; a legacy blanket allow cannot release one.
    if normalized in MANDATORY_EMPLOYER_PUBLICATION_PROVIDERS:
        return any(
            proof.source == normalized
            for proof in getattr(request, "employer_publication_proofs", None) or ()
        )
    if normalized != "workable":
        return True
    # Only an explicitly selected registered profile can publish this canary.
    # Disabling collection also stops publication of older retained results.
    return bool(
        os.getenv("JOBSIFT_WORKABLE_CANARY_ENABLED") == "true"
        and os.getenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED") == "true"
        and request.client_id == os.getenv("JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID")
        and request.destination_id
        and request.destination_id == os.getenv("JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID")
        and request.destination == f"client-sheet://{request.destination_id}"
        and request.destination_config_sha256
    )


def greenhouse_export_link_held(job) -> bool:
    """An older numeric-ID inventory row cannot bypass the new collection fence."""
    if job.source != "greenhouse" or not job.source_job_id.isascii() or not job.source_job_id.isdecimal():
        return False
    from job_scout.greenhouse_identity import greenhouse_url_conflicts

    if len(job.source_job_id) > 20:
        return True
    return greenhouse_url_conflicts(str(job.apply_url or job.canonical_url), job.source_board_id, int(job.source_job_id))


# Narrow stopgap for two verified vacancy families. These official public IDs
# do not generalize to a new alias or another board. Retire when the real
# vacancy-history policy is deployed; never infer identity from a job title.
_KALEPA_HELD_POSTINGS = frozenset({
    "6111232004", "6296091004", "6296097004", "6296273004",
    "6238099004", "6296283004", "6296297004", "6296307004",
})


def known_duplicate_or_stale_posting(source: str, board: str | None, posting_id: str | None) -> bool:
    return (
        source.strip().casefold() == "greenhouse"
        and (board or "").casefold() == "kalepa"
        and posting_id in _KALEPA_HELD_POSTINGS
    )


_GREENHOUSE_LEGACY_EXPORT_HOSTS = {
    "boards.greenhouse.io": "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io": "job-boards.eu.greenhouse.io",
}


def known_duplicate_or_stale_export_link(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        canonical_host = _GREENHOUSE_LEGACY_EXPORT_HOSTS.get(parsed.hostname or "")
        if canonical_host is not None:
            # This compatibility rule is deliberately local to the frozen
            # link fence. Credentials and ports do not identify a public host.
            if parsed.scheme not in {"http", "https"} or parsed.netloc.casefold() != parsed.hostname:
                return False
            url = parsed._replace(netloc=canonical_host).geturl()
        source, board, posting_id = source_identity(url)
    except ValueError:
        return False
    return source is not None and known_duplicate_or_stale_posting(source, board, posting_id)
