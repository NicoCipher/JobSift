"""Shared retention-age semantics for active job payloads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from job_scout.domain.models import Job


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def retention_basis(
    *,
    retention_posted_at: datetime | None,
    posted_at: datetime | None,
    first_seen_at: datetime,
) -> datetime:
    """Return the timestamp that governs full-payload retention.

    Explicit retention evidence wins, then the payload posting timestamp, then
    first-seen time for postings whose age is otherwise unknown.
    """
    return _aware(retention_posted_at or posted_at or first_seen_at)


def review_publication_known_stale(
    *, job: Job, retention_posted_at: datetime | None, now: datetime,
) -> bool:
    """A retained uncertain-preview identity needs genuinely stale publication.

    Ordinary payload pruning may still use a conservative midnight or age
    marker. A separate retention marker has no date precision, so it cannot
    establish stale Review history if it disagrees with the actual payload.
    """
    stamp = job.posted_at
    if (
        stamp is None or stamp.utcoffset() is None or now.utcoffset() is None
        or retention_posted_at is not None and (
            retention_posted_at.utcoffset() is None or retention_posted_at != stamp
        )
    ):
        return False
    try:
        stamp = stamp.astimezone(UTC)
        cutoff = now - timedelta(hours=72)
        precision = job.raw_metadata.get("date_precision")
        midnight = not (stamp.hour or stamp.minute or stamp.second or stamp.microsecond)
        if precision == "utc_day":
            # Workable's native day is corroborated in UTC, not a guessed
            # publication instant. At the exclusive upper bound all instants
            # of that day are already strictly older than the cutoff.
            return midnight and stamp + timedelta(hours=24) <= cutoff
        if precision == "instant":
            return stamp < cutoff
        if job.source == "workable":
            # All currently authoritative Workable paths declare precision.
            return False
        if precision in ("day", "date_only", "civil_day") or precision is None and midnight:
            # Ambiguous legacy midnight may be a civil-day normalization;
            # UTC-12 next midnight is the latest possible instant.
            return midnight and stamp + timedelta(hours=36) <= cutoff
        return precision is None and stamp < cutoff
    except (ValueError, OverflowError):
        return False
