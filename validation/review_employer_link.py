"""Offline review of employer HTML paired with a collected Greenhouse Job.

Run python -m validation.review_employer_link JOB.json PAGE.html BRIEF.json
--at 2026-12-15T12:00:00Z with a snapshot from job.job_url. Supply
--open-url only after confirming the ATS page is accepting applications at
that instant. Supply --builds-applications only after checking duties.
A candidate still needs normal dedupe, history, and delivery checks.
"""

import argparse
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

from job_scout.domain.models import (
    Job,
    MatchDecision,
    RemoteStatus,
    SearchBrief,
    UnknownEligibilityPolicy,
)
from job_scout.history import source_identity
from job_scout.matching.attendance import has_recurring_physical_attendance
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import posting_freshness_disposition
from job_scout.search_brief import load_search_brief

_POSTING = re.compile(
    r"https://job-boards(?:\.eu)?\.greenhouse\.io/[A-Za-z0-9._-]+/jobs/[0-9]+"
    r"/?(?:[?#][^\s]*)?"
)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls: set[str] = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        hrefs = [value for key, value in attrs if key == "href"]
        if len(hrefs) == 1 and hrefs[0] and _POSTING.fullmatch(hrefs[0]):
            self.urls.add(re.split(r"[?#]", hrefs[0])[0].rstrip("/"))


def review(
    job: Job,
    html: str,
    brief: SearchBrief,
    at: datetime,
    *,
    open_url: str | None = None,
    builds_applications: bool = False,
) -> str:
    """Report the first blocker. Never modify an inventory or delivery record."""
    if job.source != "greenhouse" or job.source_board_id in {".", ".."}:
        return "review: unsupported source"
    parser = _Links()
    parser.feed(html)
    parser.close()
    identity = (job.source, job.source_board_id, job.source_job_id)
    matches = [url for url in parser.urls if source_identity(url) == identity]
    if len(matches) != 1:
        return "review: no unique official link"
    url = matches[0]
    posted = job.posted_at
    if (
        not posted
        or posted.utcoffset() is None
        or at.utcoffset() is None
        or job.raw_metadata.get("first_published") != posted.isoformat()
    ):
        return "review: missing or conflicting first publication"
    limit = min(72, brief.posting_freshness.max_age_hours or 72)
    if at.astimezone(UTC) < posted.astimezone(UTC):
        return "review: publication in the future"
    if posting_freshness_disposition(
        posted_at=posted,
        max_age_hours=limit,
        evaluated_at=at,
        unknown_policy=UnknownEligibilityPolicy.REJECT,
    ):
        return f"reject: older than {limit} hours"
    if has_recurring_physical_attendance(job.description_text or ""):
        return "reject: recurring physical attendance"
    countries = job.eligible_countries or ({job.country} if job.country else set())
    if job.remote_status != RemoteStatus.REMOTE or not countries & brief.target_market.countries:
        return "hold: fully remote target market not established"
    decision = match_job(job, brief).decision
    if decision not in (MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH):
        return f"hold: {decision.value}"
    if not job.description_text or builds_applications is not True:
        return "review: confirm application software duties"
    if open_url != url:
        return f"review: confirm applications open at {url}"
    return f"candidate: {url}"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("job", type=Path)
    cli.add_argument("page", type=Path)
    cli.add_argument("brief", type=Path)
    cli.add_argument("--at", type=datetime.fromisoformat, required=True)
    cli.add_argument("--open-url")
    cli.add_argument("--builds-applications", action="store_true")
    args = cli.parse_args()
    print(
        review(
            Job.model_validate_json(args.job.read_bytes()),
            args.page.read_text(encoding="utf-8"),
            load_search_brief(args.brief),
            args.at,
            open_url=args.open_url,
            builds_applications=args.builds_applications,
        )
    )
