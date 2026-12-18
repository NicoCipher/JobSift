"""Independent release controls for newly staged ATS inventory."""

import os
from urllib.parse import urlsplit

from job_scout.history import source_identity


def source_publish_allowed(source: str, request) -> bool:
    if source.strip().casefold() != "workable":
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


def known_duplicate_or_stale_export_link(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        aliases = {
            "boards.greenhouse.io": "job-boards.greenhouse.io",
            "boards.eu.greenhouse.io": "job-boards.eu.greenhouse.io",
        }
        if parsed.hostname in aliases:
            if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port:
                return False
            url = parsed._replace(netloc=aliases[parsed.hostname]).geturl()
        source, board, posting_id = source_identity(url)
    except ValueError:
        return False
    return source is not None and known_duplicate_or_stale_posting(source, board, posting_id)
