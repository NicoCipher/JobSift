"""Cypher-only manual refresh. No new writer or delivery authority."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.history import source_identity
from job_scout.matching.attendance import has_recurring_physical_attendance
from job_scout.normalization.core import canonicalize_url, normalize_title
from job_scout.production_registry import sha256_json
from job_scout.storage.inventory_runs import recently_persistent_invalid_targets

# Physical worksheet fingerprint, independent of account aliases and tab titles.
_US_TAB = "7f8a8f269a258747cfbb70bfae21a2d53faebd0bffe2671481236e6dcccfedbb"


def resolve(repository):
    store = ClientDeliveryProfileStore(repository)
    destinations = ClientSheetDestinationStore(repository)
    found = []
    for profile in store.active():
        dest = destinations.get(profile.client_id, profile.destination_id, require_ready=False)
        key = f"{dest.spreadsheet_id}:{dest.sheet_id}"
        if hashlib.sha256(key.encode()).hexdigest() == _US_TAB:
            found.append((profile, dest))
    if len(found) != 1:
        raise ValueError("Expected one active profile registered to Cypher US")
    profile, dest = found[0]
    if dest.status != "ready" or profile.delivery_mode != "auto":
        raise ValueError("Cypher US requires a ready destination and existing auto permission")
    if not store.remaining_today(profile):
        raise ValueError("Cypher US has no remaining daily quota")
    # This action can only publish a newly evaluated batch. Recovery of an
    # earlier, possibly applied export belongs to the existing journal path.
    with repository.connect() as c:
        pending = c.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL) LIMIT 1",
            (dest.client_id, dest.logical_uri),
        ).fetchone()
    if pending:
        raise ValueError("Cypher has an unresolved batch; reconcile before ranked delivery")
    handle = delivery_profile_control_id(profile.client_id, profile.destination_id)
    return handle, dest


def history(connection, dest, now):
    rows = connection.execute(
        "SELECT i.export_row_json,b.delivered_at FROM daily_batches b JOIN daily_batch_items i "
        "ON b.batch_id=i.batch_id WHERE b.client_id=? AND b.destination=? "
        "AND b.status='delivered' AND b.export_after_sha256 IS NOT NULL "
        "AND b.delivered_at>=? AND b.delivered_at<=? "
        "ORDER BY b.delivered_at DESC,b.batch_id,i.ordinal LIMIT 2000",
        (dest.client_id, dest.logical_uri, (now - timedelta(days=30)).isoformat(), now.isoformat()),
    ).fetchall()
    ids = defaultdict(dict)
    lagos = ZoneInfo("Africa/Lagos")
    for row in rows:
        source, board, posting = source_identity(json.loads(row["export_row_json"])["Job Link"])
        if source in {"greenhouse", "ashby"} and board and posting:
            delivered = datetime.fromisoformat(str(row["delivered_at"]))
            day = delivered.astimezone(lagos).date() if delivered.tzinfo else None
            key = posting.lower() if source == "ashby" else posting
            ids[f"{source}:{board}"][key] = day
    return {key: (len(set(posts.values()) - {None}), len(posts)) for key, posts in ids.items()}


def prioritize(repository, registry, subset, signals, selection, now=None):
    now = now or datetime.now(UTC)
    _, dest = resolve(repository)
    selected = {t.target_identity: t for t in subset.targets}
    approved = {
        t.target_identity: t for t in registry.targets if t.source in {"greenhouse", "ashby"}
    }
    with repository.connect() as connection:
        counts = history(connection, dest, now)
        # Coverage state tracks successful or partial observations only. Do not
        # force a new check on a recently throttled or otherwise failed board.
        recent = {
            row["target_identity"]
            for row in connection.execute(
                "SELECT DISTINCT target_identity FROM inventory_target_observations "
                "WHERE source IN ('greenhouse','ashby') AND completed_at>=?",
                ((now - timedelta(hours=24)).isoformat(),),
            ).fetchall()
        }
        invalid = recently_persistent_invalid_targets(
            connection,
            now=now,
            approved={k: t.source for k, t in approved.items()},
            manual_day=True,
        )
    # Keep exact approved routes for requests, but never spend a second
    # slot on a casing variant or use it to bypass a recent observation.
    blocked = {k.casefold() for k in selected.keys() | recent | invalid.keys()}
    protected = {k.casefold() for k in counts}
    protected.update(k.casefold() for k, signal in signals.items() if signal.eligible_fresh_jobs)
    donors = defaultdict(list)
    for k in sorted(invalid):
        if k in selected and k in approved and k.casefold() not in protected:
            donors[approved[k].source].append(k)
    candidates = defaultdict(list)
    # Repeated fresh matches can establish a board before its first US delivery.
    # This also makes European employers eligible for collection, never export.
    evidence = dict(counts)
    for k, signal in signals.items():
        if k in approved and signal.eligible_observations >= 2 and signal.eligible_fresh_jobs >= 2:
            days, count = counts.get(k, (0, 0))
            evidence[k] = (days, max(count, signal.eligible_fresh_jobs))
    for k, (days, count) in evidence.items():
        if k not in approved or k.casefold() in blocked or count < 2 or k not in selection:
            continue
        stamp = selection[k].get("last_observed_at")
        last = datetime.fromisoformat(stamp) if stamp else datetime.min.replace(tzinfo=UTC)
        if last.tzinfo is not None and last <= now - timedelta(hours=24):
            candidates[approved[k].source].append((-days, -count, last, k))

    # Ashby already collects a single listing per board. Only Greenhouse
    # needs the worker's list-only override to avoid extra detail requests.
    promoted = []
    swaps = {}
    for source in ("greenhouse", "ashby"):
        available = donors[source][:12]
        swaps[source] = 0
        for _, _, _, new in sorted(candidates[source]):
            if not available:
                break
            if new.casefold() in blocked:
                continue
            del selected[available.pop(0)]
            selected[new] = approved[new]
            blocked.add(new.casefold())
            swaps[source] += 1
            if source == "greenhouse":
                promoted.append(approved[new].source_target().board_id)
    print(
        json.dumps(
            {
                "manual_replacements": sum(swaps.values()),
                "replacements_by_source": swaps,
                "eligible_repeat_failures": sum(map(len, donors.values())),
            }
        )
    )
    from job_scout.cypher_trial import MAX_BOARDS, MAX_HEALTH

    excess = max(0, len(selected) + MAX_HEALTH - MAX_BOARDS)
    sizes = Counter(t.source for t in selected.values())
    # Only unproductive, still-selected repeat failures may fund rechecks.
    for key in sorted(invalid):
        if not excess:
            break
        if key not in selected or key.casefold() in protected:
            continue
        source = selected[key].source
        if sizes[source] > 1:
            sizes[source] -= 1
            del selected[key]
            excess -= 1
    if excess:
        raise ValueError("insufficient repeat failures for the trial board budget")
    if not any(swaps.values()) and len(selected) == len(subset.targets):
        return subset, []
    targets = [selected[k] for k in sorted(selected)]
    digest = sha256_json([subset.registry_id, sorted(selected)])[:16]
    return subset.model_copy(
        update={
            "targets": targets,
            "target_counts_by_source": dict(sizes),
            "registry_id": subset.registry_id.rsplit("-", 1)[0] + "-" + digest,
        }
    ), promoted


def _backend_duties(title: str, description: str) -> bool:
    # A specialization alone cannot establish an application development role.
    return bool(
        re.fullmatch(r"(?:[a-z]+ ){1,4}engineer (?:backend|backend leaning|backend focused)", title)
        and re.search(
            r"\b(?:build|develop|implement) backend services,? (?:and )?apis\b"
            r"[^.\n]{0,100}\buser[- ]facing interfaces\b",
            description,
            re.IGNORECASE,
        )
        and re.search(
            r"\b(?:build|develop|maintain) .{0,60}(?:internal|production|safety) services\b",
            description,
            re.IGNORECASE,
        )
    )


def explicit_remote_market(job):
    """Only recover missing market evidence for already remote Greenhouse jobs."""
    if (
        job.source != "greenhouse"
        or job.remote_status.value != "remote"
        or job.country
        or job.eligible_countries
    ):
        return job
    location = (job.location_text or "").strip()
    match = re.fullmatch(r"Remote\s*[-:,]?\s+([A-Za-z ]+)", location, re.IGNORECASE)
    countries = set()
    if match:
        from job_scout.normalization.country_codes import country_name

        name = match[1].strip()
        if len(name) > 3 and (country := country_name(name)):
            countries.add(country)
    elif location.casefold() == "remote":
        body = " ".join((job.description_text or "").split())
        if re.search(
            r"(?:^|[.!?] )This (?:position|role) is fully remote and can be based in "
            r"the (?:US|United States) or Canada\.", body, re.IGNORECASE,
        ) and not re.search(
            r"\b(?:only in|must (?:reside|live|be based)|except|excluding|not open to|"
            r"not eligible|cannot hire|restricted to|Canada only|hybrid)\b", body, re.IGNORECASE,
        ):
            countries.update({"United States", "Canada"})
    if not countries:
        return job
    return job.model_copy(update={"eligible_countries": countries})


def _product_developer(job):
    title = normalize_title(job.title)
    if not re.fullmatch(r"(?:(?:senior|staff|principal) )?product engineer(?: [a-z]+){0,3}", title):
        return False
    body = " ".join((job.description_text or "").casefold().split())
    return all(re.search(pattern, body) for pattern in (
        r"\b(?:ruby on rails|django|react|spring boot|node\.js)\b",
        r"\b(?:writing code|codebase|writing software)\b",
        r"\bship(?:ping)?\b.{0,400}\bfeatures\b",
        r"\b(?:customers|users)\b.{0,150}\b(?:manage|pay|use|interact)\b",
    ))


def _explicit_staff_backend(job):
    """Require the employer's own role designation and application duties."""
    if not re.fullmatch(r"staff engineer(?: [a-z]+){1,6}", normalize_title(job.title)):
        return False
    body = " ".join((job.description_text or "").casefold().split())
    return all(re.search(pattern, body) for pattern in (
        r"\bwe['’]re looking for a staff backend engineer to\b",
        r"\bbuild services that deliver\b[^.]{1,120}\bto (?:advertisers|customers|users)\b",
        r"\bbuild\b[^.]{1,80}\bfeatures in\b",
        r"\bshipping,? and operating backend services and apis\b",
    ))


def assess_manual_role(job, brief):
    from job_scout.domain.models import MatchDecision
    from job_scout.matching.matcher import match_job

    original = match_job(job, brief)
    if (
        original.decision == MatchDecision.REJECT
        and original.rejection_reasons == ["title does not match a configured target role"]
        and (
            ("software engineer" in {normalize_title(role) for role in brief.target_roles}
             and _product_developer(job))
            or ("backend engineer" in {normalize_title(role) for role in brief.target_roles}
                and _explicit_staff_backend(job))
        )
    ):
        # Preserve the original title for exclusions and apply every other rule.
        return match_job(job, brief.model_copy(update={"target_roles": [job.title]}))
    if (
        original.decision != MatchDecision.REJECT
        or "backend engineer" not in {normalize_title(role) for role in brief.target_roles}
        or not _backend_duties(normalize_title(job.title), job.description_text or "")
    ):
        return original
    # Only use the role equivalence to check the remaining constraints.
    # Never persist a modified brief or release a duty-only match.
    checked = match_job(job, brief.model_copy(update={"target_roles": [job.title]}))
    if checked.decision == MatchDecision.REJECT:
        return original
    return checked.model_copy(
        update={
            "decision": MatchDecision.NEEDS_REVIEW,
            "matched_reasons": [
                "Backend application duties under a specialized title",
                "needs review: verify original posting and recurring attendance before release",
            ],
        }
    )


def detail_filter(briefs):
    """Keep all frozen roles, technical variants and ambiguous index titles."""
    roles = {normalize_title(role) for brief in briefs for role in brief.target_roles}
    technical = re.compile(
        r"\b(?:software|engineer\w*|develop\w*|programmer|architect|technical|"
        r"technology|digital|data|security|cloud|platform|application\w*|systems?|"
        r"mobile|web|android|ios|api|devops|sre|ai|ml|it|backend|frontend|"
        r"front end|back end|full ?stack|product|automation|computer|code)\b"
    )

    def keep(title):
        normalized = normalize_title(title)
        if not roles or not normalized or not title.isascii() or len(normalized.split()) < 2:
            return True
        return bool(technical.search(normalized)) or any(role in normalized for role in roles)

    return keep


def eligible(job, now, *, countries=frozenset({"United States"})):
    return (
        job.remote_status.value == "remote"
        and (bool(countries.intersection(job.eligible_countries)) or job.country in countries)
        and job.posted_at is not None
        and job.posted_at.utcoffset() is not None
        and timedelta(0) <= now - job.posted_at <= timedelta(hours=72)
        and bool((job.description_text or "").strip())
        and not has_recurring_physical_attendance(job.description_text)
    )


def sheet_links(gateway, dest):
    rows = gateway.read_table_rows(dest.spreadsheet_id, dest.tab_name)
    if not rows or tuple(rows[0]) != dest.header:
        raise ValueError("Cypher header drift")
    column = dest.header.index(dest.column_mapping["Job Link"])
    return {canonicalize_url(row[column]) for row in rows[1:] if len(row) > column and row[column]}


def confirmed_count(repository, dest, result, before, after):
    if result.get("batch_status") != "delivered" or not result.get("batch_id"):
        return 0
    with repository.connect() as c:
        rows = c.execute(
            "SELECT i.export_row_json FROM daily_batch_items i JOIN daily_batches b "
            "ON b.batch_id=i.batch_id WHERE b.batch_id=? AND b.client_id=? AND b.destination=? "
            "AND b.status='delivered' AND b.export_after_sha256 IS NOT NULL",
            (result["batch_id"], dest.client_id, dest.logical_uri),
        ).fetchall()
    frozen = {canonicalize_url(json.loads(row["export_row_json"])["Job Link"]) for row in rows}
    if not frozen <= after or len(frozen) != result["selected_count"]:
        raise ValueError("Cypher readback differs from the confirmed batch; reconcile before retry")

    def identity(url):
        key = source_identity(url)
        return key if all(key) else url

    return len({identity(url) for url in frozen} - {identity(url) for url in before})


def europe_brief():
    """Review-only EU/EEA, UK and Switzerland. No delivery authority."""
    from pathlib import Path

    from job_scout.search_brief import load_search_brief

    brief = load_search_brief(
        Path(__file__).resolve().parents[1]
        / "config/search_briefs/taiwo_software_remote_us_v2.json"
    )
    countries = {
        "Austria",
        "Belgium",
        "Bulgaria",
        "Croatia",
        "Cyprus",
        "Czechia",
        "Denmark",
        "Estonia",
        "Finland",
        "France",
        "Germany",
        "Greece",
        "Hungary",
        "Iceland",
        "Ireland",
        "Italy",
        "Latvia",
        "Liechtenstein",
        "Lithuania",
        "Luxembourg",
        "Malta",
        "Netherlands",
        "Norway",
        "Poland",
        "Portugal",
        "Romania",
        "Slovakia",
        "Slovenia",
        "Spain",
        "Sweden",
        "Switzerland",
    } | {"United Kingdom", "Czech Republic"}
    return brief.model_copy(
        update={
            "client_id": "cypher-europe-review",
            "target_market": brief.target_market.model_copy(update={"countries": countries}),
            "notes": "European market review only. No automatic delivery.",
        }
    )


def european_review(snapshot, existing):
    from job_scout.domain.models import MatchDecision
    from job_scout.matching.matcher import match_job

    brief = europe_brief()
    seen = {source_identity(url) for url in existing}
    candidates = set()
    for job in snapshot.jobs:
        if not eligible(job, snapshot.evaluated_at, countries=brief.target_market.countries):
            continue
        key = source_identity(str(job.job_url))
        if not all(key) or key in seen:
            continue
        if match_job(job, brief).decision == MatchDecision.STRONG_MATCH:
            candidates.add(key)
    return len(candidates)


def renew_expired(store, dest, now):
    """Retry only previously admitted, expired routes with actual sheet history."""
    import httpx

    from job_scout.source_discovery import (
        HEALTH_USER_AGENT,
        GreenhouseAttemptDenied,
        SourceAdmissionProbe,
    )
    from job_scout.storage.source_discovery import _begin_write

    with store.repository.connect() as c:
        counts = history(c, dest, now)
        keys = sorted(counts, key=lambda k: counts[k], reverse=True)[:200]
        if not keys:
            return 0
        placeholders = ",".join("?" for _ in keys)
        rows = c.execute(
            "SELECT target_identity,source,coordinates_json,latest_health_checked_at "
            "FROM source_discovery_targets WHERE admitted=1 AND latest_health_classification='active' "
            "AND latest_health_checked_at<? AND next_health_check_at<=? "
            f"AND target_identity IN ({placeholders})",
            ((now - timedelta(hours=48)).isoformat(), now.isoformat(), *keys),
        ).fetchall()
    pending = []
    stopped = set()
    with httpx.Client(timeout=10, headers={"User-Agent": HEALTH_USER_AGENT}) as client:
        probe = SourceAdmissionProbe(client, retries=0)
        for row in sorted(rows, key=lambda r: keys.index(r["target_identity"]))[:8]:
            source = row["source"]
            if source in stopped:
                continue
            try:
                result = probe.probe(
                    {"source": source, "coordinates": json.loads(row["coordinates_json"])}
                )
            except GreenhouseAttemptDenied:
                stopped.add(source)
                continue
            if result["classification"] == "rate_limited":
                stopped.add(source)
            pending.append((row, result))
    if pending:
        with store.repository.connect() as c:
            _begin_write(c)
            for row, result in pending:
                key = row["target_identity"]
                current = c.execute(
                    "SELECT latest_health_checked_at FROM source_discovery_targets WHERE target_identity=? AND admitted=1",
                    (key,),
                ).fetchone()
                if (
                    current
                    and current["latest_health_checked_at"] == row["latest_health_checked_at"]
                ):
                    store._record_health_one(c, target_identity=key, checked_at=now, result=result)
    return len(pending)
