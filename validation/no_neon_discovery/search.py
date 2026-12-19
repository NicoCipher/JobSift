"""Run company discovery and JobSift's job collectors without remote storage."""

from __future__ import annotations

import argparse
import json
import os
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import getproxies, proxy_bypass

import httpx

from job_scout.collectors.ashby import AshbyCollector
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.lever import LeverCollector
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.collectors.workday import WorkdayCollector
from job_scout.matching.matcher import match_job
from job_scout.production_registry import ProductionTarget, load_production_registry
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.run import DEFAULT_REGISTRY, run_isolated

PROVIDERS = ("greenhouse", "ashby", "lever", "workday", "smartrecruiters", "workable")
PENDING = ("pinpoint", "breezy", "personio", "teamtailor", "recruitee", "gem")
BRIEF = Path("config/search_briefs/taiwo_software_remote_us_v2.json")
CAPS = dict(zip(PROVIDERS, (1, 1, 1, 3, 2, 4), strict=True))
HOSTS = {
    "greenhouse": "boards-api.greenhouse.io", "ashby": "api.ashbyhq.com",
    "smartrecruiters": "api.smartrecruiters.com", "workable": "apply.workable.com",
}


class Meter(httpx.BaseTransport):
    """Charge the board's budget before a real request; never follow redirects."""

    def __init__(self, target, inner):
        self.inner = inner
        self.target = target
        source, coordinates = target.source, target.coordinates
        self.host = HOSTS.get(source)
        if source == "lever":
            self.host = "api.eu.lever.co" if coordinates["instance"] == "eu" else "api.lever.co"
        if source == "workday":
            self.host = coordinates["host"]
        self.limit = CAPS[source]
        self.sent = 0
        self.capped = False

    def handle_request(self, request):
        url = request.url
        workday_search = (
            self.target.source == "workday" and request.method == "POST"
            and url.path.startswith("/wday/cxs/") and url.path.endswith("/jobs")
        )
        if (
            url.scheme != "https" or url.host != self.host
            or url.port not in {None, 443} or (request.method != "GET" and not workday_search)
        ):
            raise httpx.ConnectError("blocked non-board request", request=request)
        if self.sent >= self.limit:
            self.capped = True
            raise httpx.ConnectError("board request budget exhausted", request=request)
        self.sent += 1
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


def _collector(source, client, now):
    constructors = {
        "greenhouse": lambda: GreenhouseCollector(client),
        "ashby": lambda: AshbyCollector(client),
        "lever": lambda: LeverCollector(client, delay=0),
        "workday": lambda: WorkdayCollector(client, delay=0, detail_concurrency=1),
        "smartrecruiters": lambda: SmartRecruitersCollector(client, max_pages=1),
        "workable": lambda: WorkableCollector(client, detail_budget=3, clock=lambda: now),
    }
    return constructors[source]()


def select_targets(registry, now):
    selected = {}
    for source in PROVIDERS:
        boards = [target for target in registry.targets if target.source == source]
        if boards:
            selected[source] = boards[now.date().toordinal() % len(boards)]
    if "workable" not in selected:
        boards = (("flosum", "Flosum"), ("lawnstarter", "LawnStarter"),
                  ("methods", "Methods"), ("moneyfarm", "Moneyfarm"))
        board, company = boards[now.date().toordinal() % len(boards)]
        selected["workable"] = ProductionTarget(
            target_identity=f"workable:{board}", source="workable",
            coordinates={"board": board}, company_hint=company,
        )
    return selected


def collect_review(target, brief, now, make_transport=None):
    if make_transport is None:
        host = Meter(target, None).host
        proxies = getproxies()
        proxy = None if proxy_bypass(host) else (proxies.get("https") or proxies.get("all"))
        inner = httpx.HTTPTransport(retries=0, proxy=proxy, verify=ssl.create_default_context())
    else:
        inner = make_transport()
    meter = Meter(target, inner)
    with httpx.Client(
        transport=meter, follow_redirects=False, trust_env=False, timeout=10,
        headers={"User-Agent": "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)"},
    ) as client:
        result = _collector(target.source, client, now).collect(target.source_target())
    candidates = []
    for job in result.jobs:
        match = match_job(job, brief)
        if match.decision.value not in {"strong_match", "possible_match", "needs_review"}:
            continue
        if job.posted_at is None or not now - timedelta(hours=72) <= job.posted_at <= now:
            continue
        candidates.append({"title": job.title, "url": str(job.canonical_url),
                           "posting_signal": job.posted_at.isoformat(),
                           "delivery_disposition": "unverified_review_only",
                           "match_signal": match.decision.value})
    return {
        "status": "partial_budget" if meter.capped else result.status.value,
        "board": target.target_identity, "requests": meter.sent,
        "raw_rows": result.raw_postings_received, "normalized": len(result.jobs),
        "review_only": sorted(candidates, key=lambda row: row["url"])[:25],
    }


def _job_result(future):
    try:
        return future.result()
    except (httpx.HTTPError, OSError) as exc:
        return {"status": "failed", "error_type": type(exc).__name__}


def search(registry_path, brief_path, *, skip_discovery=False, now=None,
           company_search=run_isolated, job_search=collect_review):
    now = now or datetime.now(UTC)
    targets = select_targets(load_production_registry(registry_path), now)
    brief = load_search_brief(brief_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {source: pool.submit(job_search, target, brief, now)
                for source, target in targets.items()}
        try:
            companies = company_search(registry=registry_path, max_health_checks=3,
                                       skip_discovery=skip_discovery)
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            companies = {"status": "failed", "error_type": type(exc).__name__}
        results = {source: (_job_result(jobs[source]) if source in jobs
                            else {"status": "no_approved_board", "requests": 0})
                   for source in PROVIDERS}
    results.update({source: {"status": "not_wired_in_this_lane", "requests": 0}
                    for source in PENDING})
    return {"as_of": now.isoformat(), "mode": "no_neon_review", "companies": companies,
            "providers": results, "links_published": 0, "delivery_history_checked": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--brief", type=Path, default=BRIEF)
    parser.add_argument("--skip-discovery", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(search(args.registry, args.brief, skip_discovery=args.skip_discovery),
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
