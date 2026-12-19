"""Read-only Workable/Greenhouse/Ashby comparison using the native collectors."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import httpx

from job_scout.collectors.ashby import AshbyCollector
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.models import CollectionStatus, SearchBrief, SourceTarget
from job_scout.matching.matcher import match_job

HOSTS = {
    "greenhouse": "boards-api.greenhouse.io",
    "ashby": "api.ashbyhq.com",
    "workable": "apply.workable.com",
}
DEFAULT_BOARDS = {
    "greenhouse": ("reddit", "impiricus"),
    "ashby": ("linear", "notion"),
    "workable": ("methods", "lawnstarter"),
}
BOARD = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}")
MAX_REQUESTS = 12
MAX_BYTES = 4_000_000
DEFAULT_BRIEF = Path("config/search_briefs/taiwo_software_remote_us_v2.json")


class BoundedRead(httpx.BaseTransport):
    """Single-host GETs on the provider API, with no redirect or retry transport."""

    def __init__(
        self, provider: str, allowance: int, *, upstream: httpx.BaseTransport | None = None
    ) -> None:
        self.provider = provider
        self.allowance = allowance
        self.used = 0
        self.denied = False
        self.client = httpx.Client(transport=upstream, timeout=7, follow_redirects=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        prefixes = {
            "greenhouse": ("/v1/boards/",),
            "ashby": ("/posting-api/job-board/",),
            "workable": ("/api/v1/widget/accounts/", "/api/v2/accounts/"),
        }
        if (
            self.used >= self.allowance
            or request.method != "GET"
            or request.url.scheme != "https"
            or request.url.host != HOSTS[self.provider]
            or request.url.port not in {None, 443}
            or request.url.username
            or request.url.password
            or not request.url.path.startswith(prefixes[self.provider])
        ):
            self.denied = True
            raise httpx.ConnectError("Outside comparison request allowance", request=request)
        self.used += 1
        with self.client.stream("GET", request.url) as response:
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise httpx.ReadError("Comparison response exceeds size cap", request=request)
            keep = {
                name: response.headers[name]
                for name in ("retry-after", "content-type")
                if name in response.headers
            }
            return httpx.Response(response.status_code, headers=keep, content=bytes(data))

    def close(self) -> None:
        self.client.close()


def compare_providers(
    boards: dict[str, tuple[str, ...]],
    brief: SearchBrief,
    *,
    now: datetime,
    transport_factory: Callable[[str, int], BoundedRead] = BoundedRead,
) -> dict:
    if now.utcoffset() is None or set(boards) != set(HOSTS):
        raise ValueError("A shared, timezone-aware clock and all three providers are required.")
    for cohort in boards.values():
        if not 1 <= len(cohort) <= 2 or len(set(cohort)) != len(cohort):
            raise ValueError("Use one or two distinct boards for each provider.")
        if any(not BOARD.fullmatch(board) for board in cohort):
            raise ValueError("Invalid provider board identifier.")
    now = now.astimezone(UTC)
    cutoff = now - timedelta(hours=72)
    barrier = Barrier(len(HOSTS))

    def run(provider: str) -> tuple[int, list[dict]]:
        cohort = boards[provider]
        # Reserve every list request. Concentrate Workable's remaining budget on few boards.
        detail_budget = (MAX_REQUESTS - sum(map(len, boards.values()))) // len(cohort)
        requests_per_board = 1 + detail_budget if provider == "workable" else 1
        runs = []
        total = 0
        barrier.wait(timeout=5)
        for board in cohort:
            transport = transport_factory(provider, requests_per_board)
            with httpx.Client(transport=transport, follow_redirects=False) as client:
                if provider == "workable":
                    collector = WorkableCollector(
                        client, detail_budget=detail_budget, clock=lambda: now
                    )
                elif provider == "greenhouse":
                    collector = GreenhouseCollector(client)
                else:
                    collector = AshbyCollector(client)
                result = collector.collect(SourceTarget(board_id=board, company=board))
            total += transport.used
            in_window = {
                str(job.canonical_url): job
                for job in result.jobs
                if job.posted_at and cutoff <= job.posted_at <= now
            }
            decisions = {
                url: match_job(job, brief).decision.value for url, job in in_window.items()
            }
            candidates = [
                {"url": url, "title": in_window[url].title, "decision": decision}
                for url, decision in decisions.items()
                if decision in {"strong_match", "possible_match"}
            ]
            runs.append({
                "board": board,
                "status": result.status.value,
                "complete": result.status is CollectionStatus.SUCCESS and not transport.denied,
                "requests": transport.used,
                "raw_rows": result.raw_postings_received,
                "normalized": len(result.jobs),
                "in_window": len(in_window),
                "date_basis": {
                    "greenhouse": "first_published",
                    "ashby": "last_published_not_first_verified",
                    "workable": "corroborated_publication_day",
                }[provider],
                "match_decisions": dict(Counter(decisions.values())),
                "match_candidates": candidates,
                "errors": result.errors,
            })
        return total, runs

    with ThreadPoolExecutor(max_workers=len(HOSTS)) as executor:
        futures = {provider: executor.submit(run, provider) for provider in HOSTS}
        results = {provider: future.result() for provider, future in futures.items()}
    return {
        "checked_at": now.isoformat(),
        "cutoff": cutoff.isoformat(),
        "request_limit": MAX_REQUESTS,
        "requests": sum(total for total, _ in results.values()),
        "links_published": 0,
        "providers": {provider: runs for provider, (_, runs) in results.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for provider in HOSTS:
        parser.add_argument(f"--{provider}", action="append", metavar="BOARD")
    args = parser.parse_args()
    boards = {
        provider: tuple(getattr(args, provider) or DEFAULT_BOARDS[provider])
        for provider in HOSTS
    }
    brief = SearchBrief.model_validate_json(DEFAULT_BRIEF.read_text(encoding="utf-8"))
    try:
        report = compare_providers(boards, brief, now=datetime.now(UTC))
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
