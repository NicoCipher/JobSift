"""Cypher-only manual refresh. No new writer or delivery authority."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.history import source_identity
from job_scout.matching.attendance import has_recurring_physical_attendance
from job_scout.normalization.core import canonicalize_url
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
        "SELECT i.export_row_json FROM daily_batches b JOIN daily_batch_items i "
        "ON b.batch_id=i.batch_id WHERE b.client_id=? AND b.destination=? "
        "AND b.status='delivered' AND b.export_after_sha256 IS NOT NULL "
        "AND b.delivered_at>=? AND b.delivered_at<=? "
        "ORDER BY b.delivered_at DESC,b.batch_id,i.ordinal LIMIT 2000",
        (dest.client_id, dest.logical_uri, (now - timedelta(days=30)).isoformat(), now.isoformat()),
    ).fetchall()
    ids = defaultdict(set)
    for row in rows:
        source, board, posting = source_identity(json.loads(row["export_row_json"])["Job Link"])
        if source in {"greenhouse", "ashby"} and board and posting:
            ids[f"{source}:{board}"].add(posting.lower() if source == "ashby" else posting)
    return {key: len(posts) for key, posts in ids.items()}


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
    for k, count in counts.items():
        if k not in approved or k.casefold() in blocked or count < 2 or k not in selection:
            continue
        stamp = selection[k].get("last_observed_at")
        last = datetime.fromisoformat(stamp) if stamp else datetime.min.replace(tzinfo=UTC)
        if last.tzinfo is not None and last <= now - timedelta(hours=24):
            candidates[approved[k].source].append((-count, last, k))

    # Ashby already collects a single listing per board. Only Greenhouse
    # needs the worker's list-only override to avoid extra detail requests.
    promoted = []
    swaps = {}
    for source in ("greenhouse", "ashby"):
        available = donors[source][:6]
        swaps[source] = 0
        for _, _, new in sorted(candidates[source]):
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
    if not any(swaps.values()):
        return subset, []
    targets = [selected[k] for k in sorted(selected)]
    digest = sha256_json([subset.registry_id, sorted(selected)])[:16]
    return subset.model_copy(
        update={
            "targets": targets,
            "registry_id": subset.registry_id.rsplit("-", 1)[0] + "-" + digest,
        }
    ), promoted


def eligible(job, now):
    return (
        job.remote_status.value == "remote"
        and ("United States" in job.eligible_countries or job.country == "United States")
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
