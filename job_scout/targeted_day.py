"""Private reports. Never turn test appends or unreviewed matches into deliveries."""
from collections import Counter
from datetime import datetime, timedelta

from job_scout.cypher_guard import identity
from job_scout.fresh_window import LAGOS


def report(day, now, runs, opening_urls, prior_roles, receipts, *, closed=False):
    """Use an explicit closed ledger including failures for complete-day totals.

    runs: (run_id, public report, private approved (region,url) pairs).
    receipts: (region, URL, confirmed delivery instant) from journal AND readback.
    Include late observations of the publication day, separately from delivery time.
    """
    start = datetime.combine(day, datetime.min.time(), LAGOS)
    end = start + timedelta(days=1)
    if now < end and closed:
        raise ValueError("incomplete Lagos day")
    if not runs:
        raise ValueError("no observation ledger")
    seen = {identity(url) for url in opening_urls}
    roles = {(b.casefold(), " ".join(t.casefold().split())) for b,t in prior_roles}
    counts = {region: Counter(new=0, older=0, delivered=0) for region in ("US", "Europe")}
    ids, delivered = set(), set()
    attempts = 0
    for run, summary, reviewed in runs:
        boards, requests, _ = summary["counts"]
        if run in ids or not 0 <= boards <= 453 or not 0 < requests <= 1200:
            raise ValueError("invalid trial ledger")
        ids.add(run)
        attempts += requests
        for item in summary["evidence"]:
            region, url = item["region"], item["url"]
            if (region, url) not in reviewed or item["decision"] != "strong_match":
                continue
            posted = datetime.fromisoformat(item["posted"])
            checked = datetime.fromisoformat(item["checked"])
            if (not posted <= checked <= now or checked - posted > timedelta(hours=72)
                    or checked < start or posted >= end or (checked >= end and posted < start)):
                continue
            key = identity(url)
            role = item["board"].casefold(), " ".join(item["title"].casefold().split())
            if key in seen or role in roles:
                continue
            seen.add(key)
            roles.add(role)
            counts[region]["new" if posted >= start else "older"] += 1
    for region, url, when in receipts:
        key = identity(url)
        if key not in delivered and start <= when < end and when <= now:
            counts[region]["delivered"] += 1
            delivered.add(key)
    return {
        "day": day.isoformat(),
        "closed": closed,
        "regions": counts,
        "requests": attempts,
        "per_100": {k: v["new"]*100/attempts for k,v in counts.items()},
        "milestone_met": closed and sum(v["new"] for v in counts.values()) >= 250,
    }
