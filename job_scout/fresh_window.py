"""Closed Lagos publication cohort. Never pass private comparison inputs to collection."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

LAGOS = ZoneInfo("Africa/Lagos")
BASELINE = datetime.fromisoformat("2026-12-16T12:47:49.225008+00:00")
START = datetime(2026, 12, 17, tzinfo=LAGOS)
END = START + timedelta(days=1)


def fill_spare(leads, targets, preferred, remaining):
    known = {k.casefold() for k in leads}
    for t in sorted(targets, key=lambda x: -(x.health_current_postings or 0)):
        if remaining <= 0:
            break
        if t.source != "greenhouse":
            continue
        key = t.target_identity
        if key.casefold() in known or key.split(":")[-1].casefold() not in preferred:
            continue
        leads[key] = []
        known.add(key.casefold())
        remaining -= 1


def cohort(row, now):
    when = datetime.fromisoformat(row[4])
    if now < END:
        raise ValueError("Lagos day still open")
    last = when
    if row[7] == "workable":
        last += timedelta(days=1, microseconds=-1)
    return (BASELINE < when and START <= when <= last < END and last <= now
            and now - when <= timedelta(hours=72))


def private_counts(rows, reviewed, baseline, prior, now, identity, attempts):
    """reviewed = private role, original date, attendance, regional and open checks."""
    if len({identity(r[3]) for r in baseline}) != 9 or not 0 < attempts <= 1200:
        raise ValueError("baseline or ledger mismatch")
    if now < END:
        raise ValueError("incomplete day")
    seen = {identity(url) for url in prior}
    roles = set()
    counts = {"US": 0, "Europe": 0}
    for r in [*baseline, *rows]:
        region, board, title, url = r[:4]
        role = board.casefold(), " ".join(title.lower().split())
        key = identity(url)
        if r in baseline:
            seen.add(key)
            roles.add(role)
            continue
        if (region not in counts or (region, url) not in reviewed or r[9] != "strong_match"
                or r[11] != "remote" or key in seen or role in roles or not cohort(r, now)):
            continue
        seen.add(key)
        roles.add(role)
        counts[region] += 1
    return counts, {k: 100 * v / attempts for k, v in counts.items()}
