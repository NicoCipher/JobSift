"""Read-only Greenhouse trial. No repository connections or delivery credentials."""

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.cypher_trial import MAX_BOARDS, MeteredTransport, TrialBudget
from job_scout.manual_yield import eligible, europe_brief
from job_scout.matching.matcher import match_job
from job_scout.production_registry import load_production_registry
from job_scout.search_brief import load_search_brief


def main():
    if any(
        os.getenv(k)
        for k in ("NEON_DATABASE_URL", "DATABASE_URL", "GOOGLE_APPLICATION_CREDENTIALS")
    ):
        raise RuntimeError("isolated runner required")
    budget = TrialBudget("dated-trial.sqlite")
    budget.start()
    registry = load_production_registry(Path("config/source_registries/production_active_v1.json"))
    targets = [t for t in registry.targets if t.source == "greenhouse"]
    targets.sort(key=lambda t: -(t.health_current_postings or 0))
    briefs = {
        "US": load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json"),
        "Europe": europe_brief(),
    }

    def collect(target):
        budget.debit(board=True)
        time.sleep(0.35)
        with httpx.Client(
            transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0)),
            timeout=20,
            trust_env=False,
        ) as client:
            result = GreenhouseCollector(client).collect(target.source_target())
            found = []
            for job in result.jobs:
                for region, brief in briefs.items():
                    if not eligible(
                        job, datetime.now(UTC), countries=brief.target_market.countries
                    ):
                        continue
                    if match_job(job, brief).decision.value != "strong_match":
                        continue
                    url = f"https://boards-api.greenhouse.io/v1/boards/{target.coordinates['board']}/jobs/{job.source_job_id}"
                    response = client.get(url)
                    if response.status_code != 200:
                        continue
                    detail = response.json()
                    if (
                        str(detail.get("id")) != job.source_job_id
                        or not detail.get("first_published")
                        or datetime.fromisoformat(detail["first_published"]) != job.posted_at
                    ):
                        continue
                    found.append(
                        [
                            region,
                            job.company,
                            job.title,
                            str(job.job_url),
                            job.posted_at.isoformat(),
                            job.location_text,
                            job.description_text,
                        ]
                    )
            return result.status.value, found

    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = list(pool.map(collect, targets[:MAX_BOARDS]))
    summary = {
        "status": Counter(r[0] for r in runs),
        "counts": budget.counts(),
        "now": datetime.now(UTC).isoformat(),
    }
    print(summary)
    Path("dated.json").write_text(
        json.dumps({"summary": summary, "jobs": [j for _, jobs in runs for j in jobs]})
    )


if __name__ == "__main__":
    main()
