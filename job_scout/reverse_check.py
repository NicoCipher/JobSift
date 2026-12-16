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
from job_scout.manual_yield import eligible, europe_brief
from job_scout.matching.matcher import match_job
from job_scout.search_brief import load_search_brief


def main():
    if any(os.getenv(k) for k in ("NEON_DATABASE_URL","DATABASE_URL","GOOGLE_APPLICATION_CREDENTIALS")):
        raise RuntimeError("public run only")
    leads=json.loads(Path("trial-leads.json").read_text())
    if len(leads)>MAX_BOARDS:
        raise RuntimeError("too many boards")
    budget=TrialBudget("reverse.sqlite")
    budget.start()
    for _ in range(148):  # reserve all external search queries
        budget.debit()
    briefs={"US":load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json"),"Europe":europe_brief()}
    def scan(key):
        source,board=key.split(":")
        ids=set(leads[key])
        budget.debit(board=True)
        time.sleep(.35)
        stats=Counter(boards=1,leads=len(ids))
        found=[]
        with httpx.Client(transport=MeteredTransport(budget,httpx.HTTPTransport(retries=0)),timeout=15,trust_env=False) as client:
            try:
                target=SourceTarget(board_id=board,company=board)
                collector=GreenhouseCollector(client) if source=="greenhouse" else WorkableCollector(client,detail_budget=4)
                result=collector.collect(target)
                stats[result.status.value]+=1
                for job in result.jobs:
                    direct=job.source_job_id in ids
                    stats["listed_leads"]+=int(direct)
                    if not job.posted_at or not timedelta(0)<=datetime.now(UTC)-job.posted_at<=timedelta(hours=72):
                        continue
                    stats["fresh"]+=1
                    stats["fresh_leads"]+=int(direct)
                    if job.remote_status.value in {"onsite","hybrid"}:continue
                    for region,b in briefs.items():
                        m=match_job(job,b)
                        title=any(t.lower() in job.title.lower().replace("-"," ") for t in b.target_roles)
                        ok=eligible(job,datetime.now(UTC),countries=b.target_market.countries)
                        if not (title or ok and "engineer" in job.title.lower()):continue
                        if not ok and region=="US":continue
                        if source=="greenhouse":
                            r=client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job.source_job_id}")
                            if r.status_code!=200:break
                            d=r.json()
                            if str(d["id"])!=job.source_job_id or not d.get("first_published") or datetime.fromisoformat(d["first_published"])!=job.posted_at:break
                        elif not job.apply_url:break
                        url=str(job.job_url)
                        if urlsplit(url).scheme!="https":break
                        found.append([region if ok else "check",board,job.title,url,job.posted_at.isoformat(),job.location_text,job.description_text,source,direct,m.decision.value,sorted(job.eligible_countries),job.remote_status.value])
                        break
            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                stats["incomplete"]+=1
        return source,stats,found
    totals={"greenhouse":Counter(),"workable":Counter()}
    jobs=[]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source,stats,found in pool.map(scan,leads):
            totals[source].update(stats)
            jobs.extend(found)
    summary={"sources":totals,"counts":budget.counts(),"now":datetime.now(UTC).isoformat()}
    print(summary)
    Path("reverse.json").write_text(json.dumps({"summary":summary,"jobs":jobs}))


if __name__=="__main__":
    main()
