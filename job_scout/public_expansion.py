"""Single-host, read-only trial. Public feed collection only."""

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
from job_scout.matching.matcher import match_job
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
    "reddit mozilla mercury impiricus affirm life360 kapitus gitlab canonical grafanalabs remotecom figma coinbase elastic zetaGlobal stackadapt natera planetlabs aura798 honeycomb doximity goodleap flex hatchit raya blackcloak 6sense".lower().split()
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
        for k in ("NEON_DATABASE_URL", "DATABASE_URL", "GOOGLE_APPLICATION_CREDENTIALS")
    ):
        raise RuntimeError("isolated runner required")
    budget = TrialBudget("dated-trial.sqlite")
    budget.start()
    registry = load_production_registry(Path("config/source_registries/production_active_v1.json"))
    targets = []
    for source, n in (("greenhouse", 283), ("lever", 12)):
        group = [t for t in registry.targets if t.source == source]
        group.sort(
            key=lambda t: (
                t.target_identity.split(":")[-1].lower() not in PREFERRED,
                -(t.health_current_postings or 0),
            )
        )
        targets.extend((source, t.source_target()) for t in group[:n])
    discovered = {"workable":["talentpluto","hospitable","rhondos-inc","worldviatravel","raydar","workbrew","murmuration","bask-health-1","pavago","weekday-1","flatgigs","ibmcid","pack-gamified-shopping","netguru","inttrust","kooku","minderacraft","skylight-frame","divio","two95-international-inc-3","monterail","payabl","intetics-2","vecten","tyk-technologies","boardofinnovation","flexcompute","tuxcare","sapsol-technologies-inc-7","cara-care","turing-enterprise-inc","jacobian","goglobal","huzzle","workana-premium","smartlogic","a-la-carte-solutions","creativechaos","welcomepickups","lucky-rabbit-1","staunch","dopay-8","eqltech","zipdev","squadio23","third-eye-software","aradigm","usemate","performyard","clipt","freedomfinanceeu","weatherbug","sawhorse-productions","pulsegames","blue-stout","saalex","greenberg-larraby-inc-gli","revive-media","the-halo-trust","valsoft-corp","clearlyagile","teambase-dmcc","turbine-finance","mindex","quantic-1","innovationteam","kanopi","design-shopp","steadyvision","aretum","islacare","methods","itg","livestock-information","seeq","stellar-cyber","atria-health","remofirst","jove","ripjar","ammortal","omilia-natural-language-solutions-ua-ltd","huggingface","sumble-inc","avomind","amerisave","stackbuilders","runware","zyte","boundless-networks-inc-1","salvo-software","alabama-solutions","modash","soda-data-nv"],"greenhouse":["fluxon","ingenious","xebiacee","infinniinnovationssa","ntconcepts","mirakllabs","devtechnology","twinstream","broadwayventures","encora10","doma","verantos","appian","civicplus","openteams","fanaticscollectibles","lumimeds","underdog","blockchain","nortal","turnkeycareers","prisma6","twilio","typeform","lastpass","capitaltg","coderoad","teravision","apaleo","atticor","catchcreationllc","bridgebio","pandvil","localitymediallcdbafirstdue","tensorops","i360technologiesinc","energysolutions","formativgroup","capco","rightmovecareers","kadmos3","monzo","ddome","syllo","scaleops","miris","orbisoperations","canonicaljobs","iftother","tubitv","cloudflare","nuitee","spotme","dante"]}
    new = {(s,x) for s,boards in discovered.items() for x in boards}
    targets.extend((s, SourceTarget(board_id=x, company=x)) for s,x in sorted(new))
    existing=sorted(WIDGETS,key=lambda x:x!="european-dynamics")
    targets.extend(("workable", SourceTarget(board_id=x, company=x)) for x in existing[:10])
    if len(targets)!=MAX_BOARDS:
        raise ValueError("unexpected trial scope")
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
                        if match_job(job, briefs[r]).decision.value == "strong_match"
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
        if stats["success"] and stats["normalized"]:
            stats["active"]=1
        return source+("-discovery" if (source,target.board_id) in new else "-existing"),stats,found

    totals = {}
    jobs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, stats, found in pool.map(collect, targets):
            totals.setdefault(source,Counter()).update(stats)
            jobs.extend(found)
    summary = {"sources": totals, "counts": budget.counts(), "now": datetime.now(UTC).isoformat()}
    print(summary)
    Path("public-feed.json").write_text(
        json.dumps({"summary": summary, "jobs": jobs, "discovered": discovered})
    )


if __name__ == "__main__":
    main()
