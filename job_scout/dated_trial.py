"""Single-host, read-only trial. Private snapshot required on a trusted runner."""

import hashlib
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.lever import LeverCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.cypher_trial import MAX_BOARDS, MeteredTransport, TrialBudget, posting_key
from job_scout.domain.models import SourceTarget
from job_scout.manual_yield import eligible, europe_brief
from job_scout.manual_yield import explicit_remote_market, assess_manual_role
from job_scout.reverse_check import admit_covergo
from job_scout.production_registry import load_production_registry
from job_scout.search_brief import load_search_brief

WIDGETS = [
    "workable",
    "hack-the-box",
    "learnworlds",
    "epignosis",
    "kaizen-gaming",
    "persado",
    "multicoin",
    "teamviewer",
    "peoplecert",
    "novibet",
    "founding-labs",
    "bryter",
    "remote",
    "morecom",
    "hugo",
    "booth-and-partners",
    "supportyourapp",
    "twine",
    "employment-hero",
    "instanda",
    "eu-dynamics",
    "european-dynamics",
    "seopa",
    "deel",
    "cloudlinux",
    "allwyn-uk",
    "lrn",
    "exely",
    "confluent",
    "avomas",
    "leadtech",
    "motorola",
    "software-mind",
    "upwork",
    "truelogic",
    "transperfect",
    "builderai",
    "codasip",
    "komoot",
    "iubenda",
    "speakup",
    "rydoo",
]
PREFERRED = set(
    "fleetio postscript reddit mozilla mercury impiricus affirm life360 kapitus gitlab canonical grafanalabs remotecom figma coinbase elastic zetaGlobal stackadapt natera planetlabs aura798 honeycomb doximity goodleap flex hatchit raya blackcloak 6sense".lower().split()
)


def identity(url):
    return hashlib.sha256(json.dumps(posting_key(url)).encode()).hexdigest()


def confirmed(client, source, target, job):
    if source == "workable":
        return bool(job.apply_url)
    if source == "greenhouse":
        url = (
            f"https://boards-api.greenhouse.io/v1/boards/{target.board_id}/jobs/{job.source_job_id}"
        )
        r = client.get(url)
        if r.status_code != 200:
            return False
        d = r.json()
        return (
            str(d.get("id")) == job.source_job_id
            and bool(d.get("first_published"))
            and datetime.fromisoformat(d["first_published"]) == job.posted_at
        )
    url = str(job.job_url)
    if urlsplit(url).hostname not in {"jobs.lever.co", "jobs.eu.lever.co"}:
        return False
    r = client.get(url)
    if r.status_code != 200:
        return False
    for data in re.findall(
        r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", r.text, re.IGNORECASE | re.DOTALL
    ):
        obj = json.loads(data)
        if isinstance(obj, dict) and obj.get("@type") == "JobPosting" and obj.get("datePosted"):
            posted = datetime.fromisoformat(obj["datePosted"])
            return (
                posted.date() == job.posted_at.date()
                and posted.date() >= (datetime.now(UTC) - timedelta(hours=72)).date()
            )
    return False


def main():
    if any(
        os.getenv(k)
        for k in ("TURSO_DATABASE_URL", "NEON_DATABASE_URL", "DATABASE_URL", "GOOGLE_APPLICATION_CREDENTIALS")
    ):
        raise RuntimeError("isolated runner required")
    snapshot = Path(os.environ["JOBSIFT_PRIVATE_SNAPSHOT"]).resolve(strict=True)
    if snapshot.is_relative_to(Path.cwd()) or os.getenv("GITHUB_ACTIONS"):
        raise RuntimeError("private snapshot must stay outside the public checkout and CI")
    tables = json.loads(snapshot.read_text())
    if set(tables) != {"US", "Europe"} or not tables["US"]:
        raise ValueError("two current sheet snapshots required")
    known = {identity(url) for urls in tables.values() for url in urls}
    budget = TrialBudget("dated-trial.sqlite")
    budget.start()
    registry = load_production_registry(Path("config/source_registries/production_active_v1.json"))
    targets = []
    if admit_covergo(budget):
        targets.append(("workable", SourceTarget(board_id="covergo", company="CoverGo")))
    for source, n in (("greenhouse", 310), ("lever", MAX_BOARDS - 310 - len(WIDGETS) - 1 - len(targets))):
        group = [t for t in registry.targets if t.source == source]
        group.sort(
            key=lambda t: (
                t.target_identity.split(":")[-1].lower() not in PREFERRED,
                -(t.health_current_postings or 0),
            )
        )
        targets.extend((source, t.source_target()) for t in group[:n])
    targets.extend(("workable", SourceTarget(board_id=x, company=x)) for x in WIDGETS)
    briefs = {
        "US": load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json"),
        "Europe": europe_brief(),
    }

    def collect(pair):
        source, target = pair
        budget.debit(board=True)
        time.sleep(0.4)
        stats = Counter(boards=1)
        found = []
        with httpx.Client(
            transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0)),
            timeout=15,
            trust_env=False,
        ) as client:
            try:
                collector = {
                    "lever": LeverCollector,
                    "greenhouse": GreenhouseCollector,
                    "workable": WorkableCollector,
                }[source](client)
                result = collector.collect(target)
                stats[result.status.value] += 1
                stats["normalized"] += len(result.jobs)
                for job in result.jobs:
                    now = datetime.now(UTC)
                    if not job.posted_at or not timedelta(0) <= now - job.posted_at <= timedelta(
                        hours=72
                    ):
                        continue
                    stats["recent"] += 1
                    job = explicit_remote_market(job)
                    markets = [
                        r
                        for r, b in briefs.items()
                        if eligible(job, now, countries=b.target_market.countries)
                    ]
                    if not markets:
                        continue
                    stats["remote_market"] += 1
                    regions = [
                        r
                        for r in markets
                        if assess_manual_role(job, briefs[r]).decision.value == "strong_match"
                    ]
                    if not regions:
                        continue
                    stats["strong"] += 1
                    if not confirmed(client, source, target, job):
                        continue
                    stats["confirmed"] += 1
                    found.append(
                        [
                            regions[0],
                            job.company,
                            job.title,
                            str(job.job_url),
                            job.posted_at.isoformat(),
                            job.location_text,
                            job.description_text,
                            source,
                        ]
                    )
            except (httpx.HTTPError, ValueError, TypeError):
                stats["incomplete"] += 1
        return source, stats, found

    totals = {s: Counter() for s, _ in targets}
    jobs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, stats, found in pool.map(collect, targets):
            totals[source].update(stats)
            jobs.extend(found)
    seen = set()
    unseen = []
    for row in jobs:
        try:
            k = identity(row[3])
        except ValueError:
            totals[row[-1]]["unknown_identity"] += 1
            continue
        totals[row[-1]]["prior" if k in known else "repeat" if k in seen else "unseen"] += 1
        if k not in known and k not in seen:
            unseen.append(row)
        seen.add(k)
    summary = {"sources": totals, "counts": budget.counts(), "now": datetime.now(UTC).isoformat()}
    print(summary)
    snapshot.with_name("dated-review.json").write_text(
        json.dumps({"summary": summary, "jobs": unseen})
    )


if __name__ == "__main__":
    main()
