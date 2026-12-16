"""Search results -> public employer verification. No database or sheet adapter."""
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.cypher_trial import MAX_BOARDS, MAX_REQUESTS, MeteredTransport, TrialBudget
from job_scout.domain.models import SourceTarget
from job_scout.manual_yield import (
    assess_manual_role,
    eligible,
    europe_brief,
    explicit_remote_market,
)
from job_scout.search_brief import load_search_brief

US_BRIEF = Path(__file__).resolve().parents[1] / "config/search_briefs/taiwo_software_remote_us_v2.json"
# One reviewed scope, no implicit expansion when preparing delivery.
SIX = {
    ("reddit", "8263445"): "Reddit",
    ("reddit", "8486463"): "Reddit",
    ("postscript", "8986897002"): "Postscript",
    ("mercury", "6292158004"): "Mercury",
    ("fleetio", "5327805007"): "Fleetio",
    ("impiricus", "5511994008"): "Impiricus",
}
ROOT = "https://job-boards.greenhouse.io"
ROLE = re.compile(r"\b(build|develop|implement|ship|design|maintain|writing|building)\b", re.IGNORECASE)
WORK = re.compile(r"\b(apis?|features?|services?|applications?|backend|integrations?|code|software)\b", re.IGNORECASE)


def searches(now):
    since = (now - timedelta(hours=72)).date().isoformat()
    for place in ('"Remote US"', '"United States" "Remote"', '"Remote UK" OR "Remote Germany"',
                  '"Europe" "Remote"'):
        yield (f'site:job-boards.greenhouse.io {place} ("software engineer" OR '
               f'"backend engineer" OR "fullstack engineer") after:{since} -hybrid')


def leads(urls):
    result = {}
    for url in urls:
        p = urlsplit(url)
        m = re.fullmatch(r"/([a-zA-Z0-9][a-zA-Z0-9_-]{0,99})/jobs/([0-9]{1,19})/?", p.path)
        if p.scheme == "https" and p.netloc == "job-boards.greenhouse.io" and m:
            result.setdefault(m[1], set()).add(m[2])
    return result


def shortlist(urls, recent=()):
    """Use only recent public outcomes. Never retry a board twice in this pass."""
    targets = leads(urls)
    productive = {r["board"] for run in recent for r in run["evidence"]}
    repeated = (set(recent[-1]["failures"]) & set(recent[-2]["failures"])
                if len(recent) >= 2 else set())
    chosen = leads([f"{ROOT}/{b}/jobs/{p}" for b, p in SIX])
    left = 120 - len(SIX)
    for board in sorted(targets, key=lambda b: b not in productive):
        if board in repeated or (len(chosen) >= 60 and board not in chosen):
            continue
        add = sorted(targets[board] - chosen.get(board, set()))[:left]
        if add:
            chosen.setdefault(board, set()).update(add)
            left -= len(add)
    return chosen


def excerpt(text, pattern):
    match = pattern.search(text)
    if not match:
        return ""
    return text[max(0, match.start()-52):match.end()+120].strip()


def assess(job, now, briefs):
    job = explicit_remote_market(job)
    body = " ".join((job.description_text or "").split())
    if len(body) < 500 or re.search(
        r"machine learning platform|analytics engineering|data platform|site reliability",
        job.title, re.IGNORECASE
    ):
        return None
    if re.search(r"no longer accepting applications|this (role|position) (is closed|has been filled)",
                 body, re.IGNORECASE):
        return None
    duties = [line for line in re.split(r"[.!?]\s+|\n", job.description_text or "")
              if ROLE.search(line) and WORK.search(line)]
    if not duties:
        return None
    for market, brief in briefs.items():
        if not eligible(job, now, countries=brief.target_market.countries):
            continue
        match = assess_manual_role(job, brief)
        if match.decision.value != "strong_match":
            continue
        line = max(duties, key=lambda t: len(WORK.findall(t)))
        return {
            "region": market,
            "board": job.source_board_id,
            "posting": job.source_job_id,
            "url": str(job.job_url),
            "title": job.title[:200],
            "company": job.company[:120],
            "location": (job.location_text or "")[:180],
            "posted": job.posted_at.isoformat(),
            "checked": now.isoformat(),
            "countries": sorted(job.eligible_countries | (
                        {job.country} if job.country else set())),
            "fingerprint": job.content_fingerprint,
            "duties": excerpt(line, WORK),
            "remote": excerpt(body, re.compile(r"remote", re.IGNORECASE)),
            "decision": match.decision.value,
            "matcher": match.matcher_version,
            "attendance": "no recurring attendance detected",
            "open_evidence": "listed and direct detail matched ID, title, link and first publication",
        }
    return None


def verify(client, budget, targets):
    briefs = {"US": load_search_brief(US_BRIEF), "Europe": europe_brief()}
    collector = GreenhouseCollector(client)
    accepted, failed = [], []
    for board, wanted in targets.items():
        boards, requests, _ = budget.counts()
        if boards >= min(60, MAX_BOARDS) or requests + 1 + len(wanted) > MAX_REQUESTS:
            raise RuntimeError("partial search blocked")
        budget.debit(board=True)
        api = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
        try:
            listed = client.get(api).raise_for_status().json()["jobs"]
            if not isinstance(listed, list) or not all(isinstance(x, dict) for x in listed):
                raise ValueError("malformed board")
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            failed.append(board)
            continue
        for pid in sorted(wanted):
            url = f"{ROOT}/{board}/jobs/{pid}"
            rows = [x for x in listed if str(x.get("id")) == pid]
            if len(rows) != 1 or rows[0].get("absolute_url") != url:
                continue
            try:
                first = datetime.fromisoformat(rows[0]["first_published"])
                if not timedelta() <= datetime.now(UTC)-first <= timedelta(hours=72):
                    continue
                detail = _GreenhouseJob.model_validate(client.get(f"{api}/{pid}").raise_for_status().json())
                if (str(detail.id) != pid or str(detail.absolute_url) != url
                        or detail.title != rows[0]["title"] or detail.first_published != first):
                    continue
                target = SourceTarget(board_id=board, company=SIX.get((board, pid), board))
                job = collector._normalize(detail, target)
                if str(job.job_url) != url:
                    continue
                evidence = assess(job, datetime.now(UTC), briefs)
                if evidence:
                    accepted.append(evidence)
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                failed.append(f"{board}/{pid}")
    return accepted, failed


def main():
    if any(os.getenv(k) for k in ("NEON_DATABASE_URL", "TURSO_DATABASE_URL", "DATABASE_URL",
                                  "GOOGLE_APPLICATION_CREDENTIALS")):
        raise RuntimeError("public inputs only")
    if sys.argv[1:] == ["--queries"]:
        print("\n".join(searches(datetime.now(UTC))))
        return
    data = json.loads(Path("public-leads.json").read_text())
    budget = TrialBudget("targeted.sqlite")
    budget.start()
    queries = data["queries"]
    if not isinstance(queries, list) or not queries or len(queries) > 20:
        raise ValueError("missing search ledger")
    for _ in queries:
        budget.debit()
    targets = shortlist(data["urls"], data.get("recent", [])[-2:])
    if sum(map(len, targets.values())) > 120:
        raise ValueError("shortlist required")
    with httpx.Client(transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0)),
                      trust_env=False, follow_redirects=False, timeout=15) as client:
        evidence, failed = verify(client, budget, targets)
    out = json.dumps({
        "evidence": evidence,
        "failures": failed,
        "counts": budget.counts(),
        "checked": datetime.now(UTC).isoformat(),
        "leads": len(set(data["urls"])),
    })
    Path("evidence.json").write_text(out)
    print(hashlib.sha256(out.encode()).hexdigest(), budget.counts())


if __name__ == "__main__":
    main()
