"""Four publicly reviewed Workable board identities, not posting/health claims.

The employer-hosted career pages were identified during the current review.
No provider API probe, accepting application, job freshness or permission to
publish is asserted by this data. Ordinary health and publication checks
remain authoritative.
"""

from datetime import UTC, datetime, timedelta

from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS

# Minute of the completed public board review, not a provider observation.
REVIEWED_WORKABLE_CHECKED_AT = datetime(2027, 1, 2, 4, 1, tzinfo=UTC)
REVIEWED_WORKABLE_MAX_AGE = timedelta(hours=48)
REVIEWED_WORKABLE_DISCOVERY_SOURCE = "reviewed-workable-v1"
REVIEWED_WORKABLE_BATCH = "reviewed-workable-four-public-boards"
REVIEWED_WORKABLE_BOARDS = ("flosum", "lawnstarter", "methods", "moneyfarm")


def review_is_current(now: datetime) -> bool:
    return (
        now.utcoffset() is not None
        and REVIEWED_WORKABLE_CHECKED_AT <= now
        < REVIEWED_WORKABLE_CHECKED_AT + REVIEWED_WORKABLE_MAX_AGE
    )


def reviewed_candidate_values() -> list[dict]:
    """Identity-only evidence; never marks an employer board healthy."""
    from job_scout.workable_canary_runner import _COMPANIES

    if set(REVIEWED_WORKABLE_BOARDS) != WORKABLE_ALLOWED_BOARDS or set(_COMPANIES) != WORKABLE_ALLOWED_BOARDS:
        raise ValueError("reviewed Workable boards differ from the existing approved identities")
    checked = REVIEWED_WORKABLE_CHECKED_AT
    result = []
    for board in REVIEWED_WORKABLE_BOARDS:
        url = f"https://apply.workable.com/{board}/"
        result.append({
            "target_identity": f"workable:{board}",
            "source": "workable",
            "coordinates": {"board": board},
            "company_hint": _COMPANIES[board],
            "discovery_source": REVIEWED_WORKABLE_DISCOVERY_SOURCE,
            "crawl_id": REVIEWED_WORKABLE_BATCH,
            "query_id": url,
            "captured_at": checked.strftime("%Y%m%d%H%M%S"),
            "discovered_url": url,
            "observed_at": checked,
        })
    return result
