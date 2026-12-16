"""Single-host, read-only trial. Only encrypted identities enter this process."""

import base64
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
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.lever import LeverCollector
from job_scout.collectors.workable import WorkableCollector
from job_scout.cypher_trial import MAX_BOARDS, MeteredTransport, TrialBudget, posting_key
from job_scout.domain.models import SourceTarget
from job_scout.manual_yield import eligible, europe_brief
from job_scout.matching.matcher import match_job
from job_scout.production_registry import load_production_registry
from job_scout.search_brief import load_search_brief

WIDGETS = ["workable", "hack-the-box", "learnworlds", "epignosis", "kaizen-gaming", "persado", "multicoin", "teamviewer", "peoplecert", "novibet", "founding-labs", "bryter", "remote", "morecom", "hugo", "booth-and-partners", "supportyourapp", "twine", "employment-hero", "instanda", "eu-dynamics", "european-dynamics", "seopa", "deel", "cloudlinux", "allwyn-uk", "lrn", "exely", "confluent", "avomas", "leadtech", "motorola", "software-mind", "upwork", "truelogic", "transperfect", "builderai", "codasip", "komoot", "iubenda", "speakup", "rydoo"]
PREFERRED = set(
    "reddit mozilla mercury impiricus affirm life360 kapitus gitlab canonical grafanalabs remotecom figma coinbase elastic zetaGlobal stackadapt natera planetlabs aura798 honeycomb doximity goodleap flex hatchit raya blackcloak 6sense".lower().split()
)


def identity(url):
    return hashlib.sha256(json.dumps(posting_key(url)).encode()).hexdigest()


def oaep():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    path = Path(os.environ["RUNNER_TEMP"]) / "key.pem"
    path.touch(mode=0o600, exist_ok=False)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    Path("trial.pub").write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )


def private_set(client):
    path = Path(os.environ["RUNNER_TEMP"]) / "key.pem"
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    path.unlink()
    url = f"https://raw.githubusercontent.com/{os.environ['GITHUB_REPOSITORY']}/{os.environ['GITHUB_HEAD_REF']}/trial-input.b64"
    for attempt in range(40):
        r = client.get(url, params={"run": os.environ["GITHUB_RUN_ID"], "i": attempt})
        if r.status_code == 200:
            enc = base64.b64decode(r.text)
            raw = AESGCM(key.decrypt(enc[:384], oaep())).decrypt(enc[384:396], enc[396:], None)
            return set(json.loads(raw))
        time.sleep(10)
    raise RuntimeError("No private comparison available")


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
    for source, n in (("greenhouse", 310), ("lever", MAX_BOARDS - 310 - len(WIDGETS))):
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
        return source, stats, found

    totals = {s: Counter() for s, _ in targets}
    jobs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for source, stats, found in pool.map(collect, targets):
            totals[source].update(stats)
            jobs.extend(found)
    with httpx.Client(
        transport=MeteredTransport(budget, httpx.HTTPTransport(retries=0)), trust_env=False
    ) as client:
        known = private_set(client)
    seen = set()
    for row in jobs:
        try:
            k = identity(row[3])
        except ValueError:
            totals[row[-1]]["unknown_identity"] += 1
            continue
        totals[row[-1]]["prior" if k in known else "repeat" if k in seen else "unseen"] += 1
        seen.add(k)
    summary = {"sources": totals, "counts": budget.counts(), "now": datetime.now(UTC).isoformat()}
    print(summary)
    Path("dated.json").write_text(json.dumps({"summary": summary, "jobs": jobs}))


if __name__ == "__main__":
    main()
