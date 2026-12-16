"""Manual US match verification. No production repository or sheet credentials."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.domain.models import SourceTarget
from job_scout.manual_yield import eligible
from job_scout.normalization.core import normalize_title
from job_scout.search_brief import load_search_brief


def explicit_remote_market(job):
    """Only recover missing market evidence for already remote Greenhouse jobs."""
    if (
        job.source != "greenhouse"
        or job.remote_status.value != "remote"
        or job.country
        or job.eligible_countries
    ):
        return job
    location = (job.location_text or "").strip()
    match = re.fullmatch(r"Remote\s*[-:,]?\s+([A-Za-z ]+)", location, re.IGNORECASE)
    countries = set()
    if match:
        from job_scout.normalization.country_codes import country_name

        name = match[1].strip()
        if len(name) > 3 and (country := country_name(name)):
            countries.add(country)
    elif location.casefold() == "remote":
        body = " ".join((job.description_text or "").split())
        if re.search(
            r"(?:^|[.!?] )This (?:position|role) is fully remote and can be based in "
            r"the (?:US|United States) or Canada\.",
            body,
            re.IGNORECASE,
        ) and not re.search(
            r"\b(?:only in|must (?:reside|live|be based)|except|excluding|not open to|"
            r"not eligible|cannot hire|restricted to|Canada only|hybrid)\b",
            body,
            re.IGNORECASE,
        ):
            countries.update({"United States", "Canada"})
    if not countries:
        return job
    return job.model_copy(update={"eligible_countries": countries})


def _product_developer(job):
    title = normalize_title(job.title)
    if not re.fullmatch(r"(?:(?:senior|staff|principal) )?product engineer(?: [a-z]+){0,3}", title):
        return False
    body = " ".join((job.description_text or "").casefold().split())
    return all(
        re.search(pattern, body)
        for pattern in (
            r"\b(?:ruby on rails|django|react|spring boot|node\.js)\b",
            r"\b(?:writing code|codebase|writing software)\b",
            r"\bship(?:ping)?\b.{0,400}\bfeatures\b",
            r"\b(?:customers|users)\b.{0,150}\b(?:manage|pay|use|interact)\b",
        )
    )


def _explicit_staff_backend(job):
    """Require the employer's own role designation and application duties."""
    if not re.fullmatch(r"staff engineer(?: [a-z]+){1,6}", normalize_title(job.title)):
        return False
    body = " ".join((job.description_text or "").casefold().split())
    return all(
        re.search(pattern, body)
        for pattern in (
            r"\bwe['’]re looking for a staff backend engineer to\b",
            r"\bbuild services that deliver\b[^.]{1,120}\bto (?:advertisers|customers|users)\b",
            r"\bbuild\b[^.]{1,80}\bfeatures in\b",
            r"\bshipping,? and operating backend services and apis\b",
        )
    )


def assess_manual_role(job, brief):
    from job_scout.domain.models import MatchDecision
    from job_scout.matching.matcher import match_job

    original = match_job(job, brief)
    if (
        original.decision == MatchDecision.REJECT
        and original.rejection_reasons == ["title does not match a configured target role"]
        and (
            (
                "software engineer" in {normalize_title(role) for role in brief.target_roles}
                and _product_developer(job)
            )
            or (
                "backend engineer" in {normalize_title(role) for role in brief.target_roles}
                and _explicit_staff_backend(job)
            )
        )
    ):
        # Preserve the original title for exclusions and apply every other rule.
        return match_job(job, brief.model_copy(update={"target_roles": [job.title]}))

    return original


# Only the reviewed US roles. A replacement or repost requires separate review.
CASES = {
    "postscript": ("Postscript", 8986897002, "2026-12-15T16:11:14+00:00"),
    "fleetio": ("Fleetio", 5327805007, "2026-12-15T20:56:23+00:00"),
    "reddit": ("Reddit", 8486463, "2026-12-15T18:25:18+00:00"),
}


def check(client, now):
    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    collector = GreenhouseCollector(client)
    results = []
    calls = 0

    def get(url):
        nonlocal calls
        if calls >= 6:
            raise RuntimeError("request ceiling")
        calls += 1
        response = client.get(url)
        response.raise_for_status()
        return response.json()

    for board, (company, ident, first) in CASES.items():
        base = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
        url = f"https://job-boards.greenhouse.io/{board}/jobs/{ident}"
        try:
            entries = [r for r in get(base)["jobs"] if r["id"] == ident]
            if len(entries) != 1 or datetime.fromisoformat(
                entries[0]["first_published"]
            ) != datetime.fromisoformat(first):
                continue
            item = _GreenhouseJob.model_validate(get(f"{base}/{ident}"))
            if (
                item.id != ident
                or str(item.absolute_url) != url
                or item.first_published != datetime.fromisoformat(first)
                or item.title != entries[0]["title"]
            ):
                continue
            job = explicit_remote_market(
                collector._normalize(item, SourceTarget(board_id=board, company=company))
            )
            if (
                eligible(job, now)
                and assess_manual_role(job, brief).decision.value == "strong_match"
            ):
                results.append(
                    [job.title, company, url, first, job.location_text, job.description_text]
                )
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            continue
    return {"checked": now.isoformat(), "requests": calls, "review": results}


def private_rows(report, tables, now, approved):
    """Private operator step only. Require review of current evidence before append."""
    from urllib.parse import urlsplit

    from job_scout.history import source_identity

    checked = datetime.fromisoformat(report["checked"])
    if not timedelta(0) <= now - checked <= timedelta(minutes=15):
        raise ValueError("stale evidence")
    if set(tables) != {"Jobs", "Sheet2"}:
        raise ValueError("both tabs required")
    seen = set()
    for rows in tables.values():
        if not rows or rows[0] != ["Job Title", "Company Name", "Job Link"]:
            raise ValueError("header drift")
        for row in rows[1:]:
            if len(row) != 3 or not row[2]:
                raise ValueError("incomplete row")
            url = row[2].replace(
                "https://boards.greenhouse.io/", "https://job-boards.greenhouse.io/"
            )
            provider, board, posting = source_identity(url)
            if "greenhouse.io" in urlsplit(url).netloc and (
                provider != "greenhouse" or not posting
            ):
                raise ValueError("unknown Greenhouse identity")
            if provider == "greenhouse":
                seen.add(str(posting))
    planned = []
    for title, company, url, first, *_ in report["review"]:
        provider, board, posting = source_identity(url)
        if provider != "greenhouse" or board not in CASES:
            raise ValueError("unexpected source")
        name, ident, stamp = CASES[board]
        if (company, posting, first, url) != (
            name,
            str(ident),
            stamp,
            f"https://job-boards.greenhouse.io/{board}/jobs/{ident}",
        ):
            raise ValueError("unexpected posting")
        if (
            url in approved
            and posting not in seen
            and timedelta(0) <= now - datetime.fromisoformat(first) <= timedelta(hours=72)
        ):
            planned.append([title, company, url])
            seen.add(posting)
    return planned


if __name__ == "__main__":
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0),
        follow_redirects=False,
        trust_env=False,
        timeout=15,
    ) as client:
        Path("public-review.json").write_text(json.dumps(check(client, datetime.now(UTC))))
