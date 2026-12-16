"""Reverse discovery via public job IDs. No sheet access or database credentials."""

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.cypher_trial import MAX_BOARDS, MeteredTransport, TrialBudget
from job_scout.domain.models import SourceTarget
from job_scout.manual_yield import (
    assess_manual_role,
    eligible,
    europe_brief,
    explicit_remote_market,
)
from job_scout.matching.matcher import match_job
from job_scout.search_brief import load_search_brief


def admit_covergo(budget, database="trial-local.sqlite"):
    from job_scout.production_registry import load_production_registry
    from job_scout.source_discovery import (
        SourceAdmissionProbe,
        candidate_from_url,
        overlay_admitted_targets,
    )
    from job_scout.storage.source_discovery import SourceDiscoveryStore
    from job_scout.storage.sqlite import SQLiteRepository

    now = datetime.now(UTC)
    store = SourceDiscoveryStore(SQLiteRepository(Path(database)))
    url = "https://apply.workable.com/covergo/j/55F9BB51AF/"
    candidate = candidate_from_url(url)
    store.observe_candidate(
        **candidate,
        discovery_source="official-reverse",
        crawl_id="trial",
        query_id="workable",
        captured_at=now.strftime("%Y%m%d%H%M%S"),
        discovered_url=url,
        observed_at=now,
    )
    with httpx.Client(
        transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0), health=True),
        trust_env=False,
        timeout=15,
    ) as client:
        result = SourceAdmissionProbe(client, retries=0).probe(candidate)
    store.record_health(target_identity=candidate["target_identity"], checked_at=now, result=result)
    targets, _ = store.admitted_snapshot(now=now, max_health_age_hours=48)
    registry, _ = overlay_admitted_targets(
        load_production_registry(Path("config/source_registries/production_active_v1.json")),
        targets,
    )
    return any(t.target_identity == "workable:covergo" for t in targets) and any(
        t.target_identity == "workable:covergo" for t in registry.targets
    )


def search_leads(budget, queries, search_once, leads):
    """One external index call per prompt. Null asks for one charged retry."""
    import re

    for query in queries:
        for _ in range(2):
            budget.debit()
            urls = search_once(query)
            if urls is None:
                continue
            if not isinstance(urls, list):
                raise TypeError("expected an array of URLs")
            for url in urls:
                p = urlsplit(url)
                if p.scheme != "https":
                    continue
                for host, source, route in [
                    ("job-boards.greenhouse.io", "greenhouse", "jobs"),
                    ("apply.workable.com", "workable", "j"),
                ]:
                    match = re.fullmatch(
                        r"/([A-Za-z0-9_.-]+)/" + route + r"/([A-Za-z0-9]+)/?", p.path
                    )
                    if p.netloc == host and match and match[1] not in {".", ".."}:
                        key = source + ":" + match[1]
                        if key in leads or len(leads) < MAX_BOARDS - 1:
                            ids = leads.setdefault(key, [])
                            if match[2] not in ids:
                                ids.append(match[2])
            break


INDEXES = (
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
    "https://remoteok.com/api",
    "https://himalayas.app/jobs/api?limit=20&offset=0",
)


def index_urls(client, endpoint):
    """Public indexes supply URLs only. Never follow an index redirect or accept its date."""
    import re

    try:
        response = client.get(endpoint)
        if response.status_code in (502, 503, 504):
            return None
        response.raise_for_status()
        data = response.json()
    except (httpx.TimeoutException, httpx.NetworkError):
        return None
    except (httpx.HTTPError, ValueError):
        return []
    rows = data.get("jobs", []) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    urls = []
    for row in rows:
        if not isinstance(row, dict) or row.get("active") is False:
            continue
        title = str(row.get("title") or row.get("position") or "")
        if not re.search(r"engineer|developer|full.?stack|backend|frontend", title, re.IGNORECASE):
            continue
        location = str(row.get("locations") or row.get("location") or "")
        if endpoint == INDEXES[0] and "remote" not in location.lower():
            continue
        url = row.get("applicationLink") or row.get("apply_url") or row.get("url")
        if isinstance(url, str) and url.startswith(
            (
                "https://job-boards.greenhouse.io/",
                "https://apply.workable.com/",
                "https://boards.greenhouse.io/",
            )
        ):
            urls.append(
                url.replace("https://boards.greenhouse.io/", "https://job-boards.greenhouse.io/")
            )
    return urls


def automatic_leads(budget, leads, transport=None):
    with httpx.Client(
        transport=transport or httpx.HTTPTransport(retries=0),
        trust_env=False,
        follow_redirects=False,
        timeout=20,
    ) as client:

        def search(endpoint):
            urls = index_urls(client, endpoint)
            print(
                "index",
                urlsplit(endpoint).hostname,
                "transient failure" if urls is None else len(urls),
            )
            return urls

        search_leads(budget, INDEXES, search, leads)


def prompt_once(query):
    print(query, flush=True)
    return json.loads(input())


def lagos_bucket(posted, day, observed):
    from zoneinfo import ZoneInfo

    if posted.tzinfo is None or observed.tzinfo is None:
        raise ValueError("aware timestamps required")
    start = datetime.combine(day, datetime.min.time(), tzinfo=ZoneInfo("Africa/Lagos"))
    if start + timedelta(days=1) > observed:
        raise ValueError("incomplete day")
    if not timedelta(0) <= observed - posted <= timedelta(hours=72):
        return "outside"
    if posted < start:
        return "older"
    return "new" if posted < start + timedelta(days=1) else "later"


def private_review(rows, tables):
    """Call only on the private runner. Return candidates, never publish."""
    from job_scout.cypher_trial import posting_key

    if os.getenv("GITHUB_ACTIONS") or set(tables) != {"US", "Europe"} or not tables["US"]:
        raise ValueError("both private snapshots required outside public CI")
    seen = {posting_key(url) for urls in tables.values() for url in urls}
    review = []
    for row in rows:
        if row[0] not in tables or row[9] != "strong_match" or row[14] == "outside":
            continue
        key = posting_key(row[3])
        if key not in seen:
            seen.add(key)
            review.append(row)
    return review


def main():
    import argparse
    import re

    parser = argparse.ArgumentParser(
        description="Use a clean directory per trial. Replay saved leads or answer each precharged query with one JSON array of public URLs. Enter null to retry once."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--search", action="store_true")
    mode.add_argument("--auto", action="store_true")
    parser.add_argument("--fresh-window", action="store_true")
    args = parser.parse_args()
    if args.fresh_window:
        from job_scout.fresh_window import END, fill_spare

        if not args.auto or not END <= datetime.now(UTC) < END + timedelta(hours=48):
            parser.error("use --auto after the cohort closes and within its freshness window")
    if any(
        os.getenv(k)
        for k in (
            "TURSO_DATABASE_URL",
            "NEON_DATABASE_URL",
            "DATABASE_URL",
            "GOOGLE_APPLICATION_CREDENTIALS",
        )
    ):
        raise RuntimeError("public run only")
    leads = json.loads(Path("trial-leads.json").read_text())
    if len(leads) + 1 > MAX_BOARDS:
        raise RuntimeError("too many boards")
    budget = TrialBudget("reverse.sqlite")
    budget.start()
    queries = Path("trial-searches.txt").read_text().splitlines()
    if args.auto:
        automatic_leads(budget, leads)
    if args.search:
        cutoff = (datetime.now(UTC) - timedelta(hours=72)).date().isoformat()
        search_leads(
            budget,
            [q.split(" after:")[0] + " after:" + cutoff for q in queries],
            prompt_once,
            leads,
        )
    for key in leads:
        if not re.fullmatch(r"(?:greenhouse|workable):[A-Za-z0-9][A-Za-z0-9_.-]*", key):
            raise ValueError("invalid board")
    admitted = admit_covergo(budget)
    if not admitted:
        leads.pop("workable:covergo", None)
    if args.fresh_window:
        from job_scout.dated_trial import PREFERRED
        from job_scout.production_registry import load_production_registry

        registry = load_production_registry(Path("config/source_registries/production_active_v1.json"))
        fill_spare(leads, registry.targets, PREFERRED, MAX_BOARDS - budget.counts()[0] - len(leads))
    briefs = {
        "US": load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json"),
        "Europe": europe_brief(),
    }

    def scan(key):
        source, board = key.split(":")
        ids = set(leads[key])
        budget.debit(board=True)
        time.sleep(0.35)
        stats = Counter(boards=1, leads=len(ids))
        found = []
        with httpx.Client(
            transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0)),
            timeout=15,
            trust_env=False,
        ) as client:
            try:
                target = SourceTarget(board_id=board, company=board)
                collector = (
                    GreenhouseCollector(client)
                    if source == "greenhouse"
                    else WorkableCollector(client, detail_budget=4)
                )
                result = collector.collect(target)
                stats[result.status.value] += 1
                for job in result.jobs:
                    direct = job.source_job_id in ids
                    stats["listed_leads"] += int(direct)
                    if not job.posted_at or not timedelta(0) <= datetime.now(
                        UTC
                    ) - job.posted_at <= timedelta(hours=72):
                        continue
                    stats["fresh"] += 1
                    stats["fresh_leads"] += int(direct)
                    if job.remote_status.value in {"onsite", "hybrid"}:
                        continue
                    raw = job
                    job = explicit_remote_market(raw)
                    for region, b in briefs.items():
                        m = assess_manual_role(job, b)
                        title = any(
                            t.lower() in job.title.lower().replace("-", " ") for t in b.target_roles
                        )
                        ok = eligible(job, datetime.now(UTC), countries=b.target_market.countries)
                        if not (title or ok and "engineer" in job.title.lower()):
                            continue
                        if not ok and region == "US":
                            continue
                        if source == "greenhouse":
                            r = client.get(
                                f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job.source_job_id}"
                            )
                            if r.status_code != 200:
                                break
                            d = r.json()
                            if (
                                str(d["id"]) != job.source_job_id
                                or not d.get("first_published")
                                or datetime.fromisoformat(d["first_published"]) != job.posted_at
                            ):
                                break
                        elif not job.apply_url:
                            break
                        url = str(job.job_url)
                        if urlsplit(url).scheme != "https":
                            break
                        found.append(
                            [
                                region if ok else "check",
                                board,
                                job.title,
                                url,
                                job.posted_at.isoformat(),
                                job.location_text,
                                job.description_text,
                                source,
                                direct,
                                m.decision.value,
                                sorted(job.eligible_countries),
                                job.remote_status.value,
                                match_job(raw, b).decision.value,
                                sorted(raw.eligible_countries),
                            ]
                        )
                        break
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                stats["incomplete"] += 1
        return source, stats, found

    totals = {"greenhouse": Counter(), "workable": Counter()}
    jobs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, stats, found in pool.map(scan, leads):
            totals[source].update(stats)
            jobs.extend(found)
    observed = datetime.now(UTC)
    from zoneinfo import ZoneInfo

    day = observed.astimezone(ZoneInfo("Africa/Lagos")).date() - timedelta(days=1)
    for row in jobs:
        posted = datetime.fromisoformat(row[4])
        bucket = lagos_bucket(posted, day, observed)
        if row[7] == "workable" and bucket != lagos_bucket(
            posted + timedelta(days=1, microseconds=-1), day, observed
        ):
            bucket = "uncertain"
        row.append(bucket)
    summary = {
        "lagos_day": day.isoformat(),
        "covergo_admitted": admitted,
        "sources": totals,
        "counts": budget.counts(),
        "now": observed.isoformat(),
    }
    print(summary)
    Path("reverse.json").write_text(json.dumps({"summary": summary, "jobs": jobs}))


if __name__ == "__main__":
    main()
