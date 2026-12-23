"""Run company discovery and JobSift's job collectors without remote storage."""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx

from job_scout.collectors.ashby import AshbyCollector
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.lever import LeverCollector
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.greenhouse_request import GreenhouseAttemptDenied
from job_scout.incremental_funnel import validate_adapter_contracts
from job_scout.matching.matcher import match_job
from job_scout.production_registry import ProductionTarget, load_production_registry
from job_scout.search_brief import load_search_brief
from job_scout.source_discovery import candidate_from_url
from validation.no_neon_discovery.europe import (
    EUROPE_BOARD_URLS,
    EUROPE_PROVIDERS,
    MAX_BODY_BYTES,
    collect_europe_review,
)
from validation.no_neon_discovery.optional import OPTIONAL_PROVIDERS, collect_optional
from validation.no_neon_discovery.review_feed_checkpoint import ReviewFeedCheckpoint
from validation.no_neon_discovery.run import DEFAULT_REGISTRY, run_isolated
from validation.no_neon_discovery.workday_policy import collect_workday_list_only

PROVIDERS = ("greenhouse", "ashby", "lever", "workday", "smartrecruiters", "workable")
BRIEF = Path("config/search_briefs/taiwo_software_remote_us_v2.json")
CAPS = dict(zip(PROVIDERS, (1, 1, 1, 1, 2, 4), strict=True))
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
    if "smartrecruiters" not in selected:
        # Public benchmark control from docs/smartrecruiters-provider.md.
        # This transient target never enters the production registry.
        selected["smartrecruiters"] = ProductionTarget(
            target_identity="smartrecruiters:servicenow", source="smartrecruiters",
            coordinates={"board": "ServiceNow"}, company_hint="ServiceNow",
        )
    if "workable" not in selected:
        boards = (("flosum", "Flosum"), ("lawnstarter", "LawnStarter"),
                  ("methods", "Methods"), ("moneyfarm", "Moneyfarm"))
        board, company = boards[now.date().toordinal() % len(boards)]
        selected["workable"] = ProductionTarget(
            target_identity=f"workable:{board}", source="workable",
            coordinates={"board": board}, company_hint=company,
        )
    return selected


def _https_transport(host):
    proxies = getproxies()
    proxy = None if proxy_bypass(host) else (proxies.get("https") or proxies.get("all"))
    return httpx.HTTPTransport(retries=0, proxy=proxy, verify=ssl.create_default_context())


def collect_review(target, brief, now, make_transport=None):
    validate_adapter_contracts((target.source,))
    if make_transport is None:
        inner = _https_transport(Meter(target, None).host)
    else:
        inner = make_transport()
    meter = Meter(target, inner)
    deferrals = []
    with httpx.Client(
        transport=meter, follow_redirects=False, trust_env=False, timeout=10,
        headers={"User-Agent": "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)"},
    ) as client:
        source_target = target.source_target()
        if target.source == "workday":
            result = collect_workday_list_only(
                source_target, client, observed_at=now, on_defer=deferrals.append,
            )
        else:
            result = _collector(target.source, client, now).collect(source_target)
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
        "detail": ("workday_first_page_no_retry" if target.source == "workday" else None),
        "board": target.target_identity, "requests": meter.sent,
        "board_scope": ("isolated_public_control" if target.target_identity ==
                        "smartrecruiters:servicenow" else "pinned_or_allowlisted"),
        "raw_rows": result.raw_postings_received, "normalized": len(result.jobs),
        **({"retry_not_before": deferrals[0].isoformat()} if deferrals else {}),
        "review_only": sorted(candidates, key=lambda row: row["url"])[:25],
    }


def _run_job_search(job_search, target, brief, now):
    try:
        return job_search(target, brief, now)
    except GreenhouseAttemptDenied as hold:
        return {
            "board": target.target_identity, "status": "local_authorization_hold",
            "hold_phase": hold.phase.value, "requests": 0, "review_only": [],
        }


def _job_result(future):
    try:
        return future.result()
    except (httpx.HTTPError, OSError) as exc:
        return {"status": "failed", "error_type": type(exc).__name__}


def _europe_get(url, *, headers=None):
    if url not in EUROPE_BOARD_URLS.values():
        raise ValueError("Unregistered European control board.")
    with (
        httpx.Client(
            transport=_https_transport(httpx.URL(url).host), trust_env=False,
            follow_redirects=False, timeout=10,
        ) as client,
        client.stream("GET", url, headers={"Accept-Encoding": "identity", **(headers or {})}) as response,
    ):
        if response.status_code != 200:
            return httpx.Response(response.status_code, headers=response.headers, request=response.request)
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise httpx.ReadError("Unexpected feed encoding.", request=response.request)
        content = bytearray()
        for chunk in response.iter_raw(chunk_size=65_536):
            content.extend(chunk)
            if len(content) > MAX_BODY_BYTES:
                raise httpx.ReadError("Feed exceeds fixed byte cap.", request=response.request)
        return httpx.Response(
            response.status_code, headers=response.headers, content=bytes(content),
            request=response.request,
        )


def search(registry_path, brief_path, *, skip_discovery=False, now=None,
           company_search=run_isolated, job_search=collect_review, europe_get=_europe_get,
           optional_search=collect_optional, feed_checkpoint=None):
    now = now or datetime.now(UTC)
    targets = select_targets(load_production_registry(registry_path), now)
    brief = load_search_brief(brief_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {source: pool.submit(_run_job_search, job_search, target, brief, now)
                for source, target in targets.items()}
        europe = {source: pool.submit(collect_europe_review, source, now, get=europe_get,
                                      checkpoint=feed_checkpoint)
                  for source in EUROPE_PROVIDERS}
        optional = {source: pool.submit(optional_search, source, brief, now)
                    for source in OPTIONAL_PROVIDERS}
        try:
            companies = company_search(registry=registry_path, max_health_checks=3,
                                       skip_discovery=skip_discovery)
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            companies = {"status": "failed", "error_type": type(exc).__name__}
        results = {source: (_job_result(jobs[source]) if source in jobs
                            else {"status": "no_approved_board", "requests": 0})
                   for source in PROVIDERS}
        results.update({source: _job_result(task) for source, task in europe.items()})
        results.update({source: _job_result(task) for source, task in optional.items()})
    return {"as_of": now.isoformat(), "mode": "no_neon_review", "companies": companies,
            "providers": results, "links_published": 0, "delivery_history_checked": False}


_BOARD_ROOT_HOSTS = {
    "boards.greenhouse.io": ("greenhouse", None),
    "job-boards.greenhouse.io": ("greenhouse", None),
    "jobs.ashbyhq.com": ("ashby", None),
    "jobs.smartrecruiters.com": ("smartrecruiters", None),
    "jobs.lever.co": ("lever", "global"),
    "jobs.eu.lever.co": ("lever", "eu"),
}


def _board_root_target(parsed):
    # EU Greenhouse roots are deliberately not routed to the global API.
    selection = _BOARD_ROOT_HOSTS.get(parsed.netloc.lower())
    path = re.fullmatch(r"/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?", parsed.path)
    if selection is None or path is None or parsed.query or parsed.fragment:
        return None
    source, instance = selection
    token = path[1].casefold() if source == "smartrecruiters" else path[1]
    coordinates = {"board": token} if instance is None else {"instance": instance, "site": token}
    identity = f"{source}:{token}" if instance is None else f"{source}:{instance}:{token}"
    return ProductionTarget(
        source=source, target_identity=identity, coordinates=coordinates, company_hint=token,
    )


def review_board_urls(urls, registry_path, brief_path, *, now=None, job_search=collect_review):
    """Verify up to three externally found ATS boards, without admitting them."""
    if not 1 <= len(urls) <= 3:
        raise ValueError("Supply one to three public board URLs.")
    known = {target.target_identity.casefold()
             for target in load_production_registry(registry_path).targets}
    brief, now = load_search_brief(brief_path), now or datetime.now(UTC)
    targets = []
    for url in urls:
        if (len(url) > 512 or not url.isascii()
                or any(ord(ch) <= 32 or ord(ch) in {92, 127} for ch in url)):
            raise ValueError("Invalid board URL.")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443}:
            raise ValueError("Public HTTPS ATS URLs only.")
        root = _board_root_target(parsed)
        if root is not None:
            targets.append(root)
            continue
        # The historical extractor is deliberately broader. Supplemental
        # SmartRecruiters input must be a board root or exact hosted posting.
        if parsed.hostname == "jobs.smartrecruiters.com" and (
            parsed.netloc.casefold() != "jobs.smartrecruiters.com"
            or parsed.fragment
            or not re.fullmatch(
                r"/[A-Za-z0-9][A-Za-z0-9_-]{0,127}/[0-9]{1,30}"
                r"(?:-[A-Za-z0-9_-]{1,260})?(?:/apply)?/?",
                parsed.path,
            )
        ):
            raise ValueError("Use an exact public SmartRecruiters board or posting URL.")
        candidate = candidate_from_url(url)
        if candidate is None or candidate["source"] not in {
            "greenhouse", "ashby", "lever", "smartrecruiters",
        }:
            raise ValueError("Use a supported public ATS board or posting URL.")
        targets.append(ProductionTarget.model_validate(candidate))
    results, seen = [], set()
    for target in targets:
        identity = target.target_identity
        key = identity.casefold()
        if key in known or key in seen:
            results.append({"board": identity, "status": "already_known", "requests": 0})
            continue
        seen.add(key)
        report = _run_job_search(job_search, target, brief, now)
        results.append(report | {"board_scope": "unadmitted_candidate"})
    return {"mode": "supplemental_board_review", "boards": results, "links_published": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--brief", type=Path, default=BRIEF)
    parser.add_argument("--skip-discovery", action="store_true")
    parser.add_argument("--board-url", action="append", default=[])
    parser.add_argument("--review-feed-checkpoint", type=Path,
                        help="Optional private local checkpoint for the three review-only feeds")
    args = parser.parse_args()
    if args.board_url and args.review_feed_checkpoint is not None:
        parser.error("--review-feed-checkpoint only applies to the standard source review")
    os.umask(0o077)
    try:
        if args.board_url:
            report = review_board_urls(args.board_url, args.registry, args.brief)
        else:
            checkpoint = (
                ReviewFeedCheckpoint.load(args.review_feed_checkpoint, EUROPE_BOARD_URLS)
                if args.review_feed_checkpoint is not None else None
            )
            report = search(args.registry, args.brief, skip_discovery=args.skip_discovery,
                            feed_checkpoint=checkpoint)
            if checkpoint is not None:
                checkpoint.save(args.review_feed_checkpoint)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
