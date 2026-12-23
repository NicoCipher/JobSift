"""Assess date evidence for review, without granting delivery authority."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Literal

from .review import PersonioLead

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)

Disposition = Literal["unknown", "stale", "within_window", "cutoff_uncertain"]


@dataclass(frozen=True)
class PublicationReview:
    disposition: Disposition
    earliest_possible: datetime | None = None
    latest_possible: datetime | None = None


def assess_date_posted(
    *,
    lead: PersonioLead,
    official_url: str,
    position_id: str,
    date_posted: str | None,
    observed_open_at: datetime,
    now: datetime,
) -> PublicationReview:
    """Classify a matched public JobPosting date, never produce an exact delivery proof.

    Caller must validate the captured employer page, match the JobPosting schema
    to the position, and confirm it is open. Feed createdAt is not accepted here.
    Even within_window only describes the ad date; Personio permits copying jobs
    to new drafts and this page provides no parent-vacancy history.
    """
    if (
        lead.listing_url != official_url
        or lead.position_id != position_id
        or observed_open_at.utcoffset() is None
        or now.utcoffset() is None
        or not timedelta(0) <= now - observed_open_at <= timedelta(minutes=5)
        or not isinstance(date_posted, str)
    ):
        return PublicationReview("unknown")
    try:
        if _DAY.fullmatch(date_posted):
            day = date.fromisoformat(date_posted)
            # No documented zone: use the full civil-day interval across UTC−12 to UTC+14.
            earliest = datetime.combine(day, time.min, timezone(timedelta(hours=14)))
            latest = datetime.combine(day, time.max, timezone(timedelta(hours=-12)))
        elif _TIMESTAMP.fullmatch(date_posted):
            stamp = datetime.fromisoformat(date_posted)
            if not timedelta(hours=-12) <= stamp.utcoffset() <= timedelta(hours=14):
                return PublicationReview("unknown")
            earliest = latest = stamp
        else:
            return PublicationReview("unknown")
        earliest, latest = earliest.astimezone(UTC), latest.astimezone(UTC)
    except (ValueError, OverflowError):
        return PublicationReview("unknown")

    observed = observed_open_at.astimezone(UTC)
    if earliest > observed:
        return PublicationReview("unknown")
    # A directly observed open listing was public no later than the capture.
    latest = min(latest, observed)
    cutoff = now.astimezone(UTC) - timedelta(hours=72)
    if latest < cutoff:
        result: Disposition = "stale"
    elif earliest < cutoff:
        result = "cutoff_uncertain"
    else:
        result = "within_window"
    return PublicationReview(result, earliest, latest)
