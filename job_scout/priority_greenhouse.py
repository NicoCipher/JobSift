"""Bounded scheduled Greenhouse substitutions and read-only attribution.

The shortlist is deliberately not a discovery or admission policy.
"""

import json
from datetime import UTC, datetime, timedelta

from job_scout.history import source_identity
from job_scout.production_registry import sha256_json
from job_scout.storage.inventory_runs import (
    _REPEAT_INVALID_ROUTE_LIMIT,
    _invalid_hints,
    _invalid_route_evidence,
    _observation_time,
)

PRIORITY = ("reddit", "impiricus")
DONORS = ("cocoon", "coverahealth", "cycles", "dnsfilter")
DUE = timedelta(hours=24)
HISTORY_CAP = 32768


def _read_history(connection, identities):
    """Exact routes, bounded fields, fail closed before large PG responses."""
    if getattr(connection, "is_postgres", False):
        placeholders = ",".join("(?)" for _ in identities)
        connection.execute("SET LOCAL statement_timeout = '5s'")
        row = connection.execute(
            f"""
            WITH wanted(identity) AS (VALUES {placeholders}),
            evidence AS (
                SELECT o.target_identity,o.source,o.started_at,o.completed_at,o.status,
                       o.raw_postings_received,o.normalized_jobs,r.status AS run_status,
                       r.started_at AS run_started_at,r.completed_at AS run_completed_at
                FROM wanted w CROSS JOIN LATERAL (
                    SELECT * FROM inventory_target_observations
                    WHERE target_identity=w.identity LIMIT ?
                ) o JOIN inventory_runs r ON r.run_id=o.run_id
            ), payload AS MATERIALIZED (
                SELECT COALESCE(jsonb_agg(to_jsonb(evidence)), '[]'::jsonb)::text AS body
                FROM evidence
            )
            SELECT CASE WHEN octet_length(body)<=? THEN body ELSE NULL END AS body
            FROM payload
            """,
            (*identities, _REPEAT_INVALID_ROUTE_LIMIT + 1, HISTORY_CAP),
        ).fetchone()
        return None if not row or row["body"] is None else json.loads(row["body"])
    rows = [dict(row) for row in _invalid_route_evidence(connection, identities)]
    return rows if len(json.dumps(rows).encode()) <= HISTORY_CAP else None


def _due(rows, state, now):
    if len(rows) > _REPEAT_INVALID_ROUTE_LIMIT:
        return False
    try:
        if state.get("first_discovered_at") and _observation_time(state["first_discovered_at"]) > now:
            return False
        if state.get("last_observed_at") and _observation_time(state["last_observed_at"]) > now - DUE:
            return False
        for row in rows:
            if row["source"] != "greenhouse" or row["run_status"] == "running":
                return False
            started, completed, run_started, committed = (
                _observation_time(row[field]) for field in
                ("started_at", "completed_at", "run_started_at", "run_completed_at")
            )
            if not run_started <= started <= completed <= committed <= now - DUE:
                return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return True


def _deferred(state):
    return any(state.get(key) for key in (
        "repeat_invalid_deferred", "retry_deferred", "pilot_replacement_ineligible"
    ))


def prioritize(repository, registry, subset, signals, selection, *, now=None):
    """Substitute only ordinary-selected, repeatedly invalid, zero-yield slots.

    Any overlapping Greenhouse deferral disables the rule. No additional slot,
    admission, retry, or persisted state is introduced.
    """
    now = now or datetime.now(UTC)
    if now.utcoffset() is None or any(
        key.startswith("greenhouse:") and _deferred(state)
        for key, state in selection.items()
    ):
        return subset, {}
    approved = {t.target_identity: t for t in registry.targets}
    selected = {t.target_identity: t for t in subset.targets}

    def exact(board):
        key = f"greenhouse:{board}"
        return key in approved and [
            t.target_identity for t in registry.targets
            if t.source == "greenhouse" and t.coordinates["board"].casefold() == board
        ] == [key] and key in selection

    candidates = [
        f"greenhouse:{b}" for b in PRIORITY if exact(b)
        and f"greenhouse:{b}" not in selected
        and _due([], selection[f"greenhouse:{b}"], now)
    ]
    donors = [
        f"greenhouse:{b}" for b in DONORS if exact(b)
        and f"greenhouse:{b}" in selected
        and not (f"greenhouse:{b}" in signals
                 and signals[f"greenhouse:{b}"].eligible_fresh_jobs)
    ]
    if not candidates or not donors:
        return subset, {}
    # Optional improvement: unavailable evidence must preserve the ordinary plan.
    try:
        with repository.connect() as connection:
            rows = _read_history(connection, tuple(candidates + donors))
    except Exception as error:  # noqa: BLE001 - optional evidence adapters must fail closed.
        print(json.dumps({"priority_greenhouse_evidence_unavailable": type(error).__name__}))
        return subset, {}
    if rows is None:
        return subset, {}
    by_target = {key: [] for key in candidates + donors}
    for row in rows:
        by_target[row["target_identity"]].append(row)
    invalid = _invalid_hints(
        {key: {"greenhouse"} for key in donors}, by_target,
        now=now, oldest=now - timedelta(days=7), cooldown=timedelta(hours=12),
    )
    available = [
        d for d in donors if d in invalid
        and not any(r["run_status"] == "running" for r in by_target[d])
    ]
    due = [c for c in candidates if _due(by_target[c], selection[c], now)]
    swaps = {c.removeprefix("greenhouse:"): d.removeprefix("greenhouse:")
             for c, d in zip(due, available)}
    if not swaps:
        return subset, {}
    for candidate, donor in swaps.items():
        del selected[f"greenhouse:{donor}"]
        selected[f"greenhouse:{candidate}"] = approved[f"greenhouse:{candidate}"]
    digest = sha256_json([subset.registry_id, sorted(selected)])[:16]
    return subset.model_copy(update={
        "targets": [selected[k] for k in sorted(selected)],
        "registry_id": subset.registry_id.rsplit("-", 1)[0] + "-" + digest,
    }), swaps


def observation_evidence(plan, report, artifacts):
    """Freeze only successful, fresh, first-published, previously unknown IDs.

    This is sourcing evidence, NOT a delivery count. No sheet or database read.
    """
    swaps = plan.priority_greenhouse_swaps
    tracked = [b for b in PRIORITY if b in (plan.priority_greenhouse_tracked or [])]
    evidence = {"swaps": swaps, "tracked": tracked, "jobs": {}}
    # Normal cohorts may be globally partial because unrelated boards failed.
    # A validated successful target is still authoritative sourcing evidence.
    # This report does not authorize delivery or override a local hold.
    if (
        not tracked or report.replayed or report.local_authorization_holds
        or report.status not in {"success", "partial"}
    ):
        return evidence
    known = {
        state.board_id: set(state.known_source_job_ids)
        for state in (plan.incremental_target_state or []) if state.source == "greenhouse"
    }
    for artifact in artifacts:
        for target in artifact.targets:
            board = target.target_identity.removeprefix("greenhouse:")
            if (
                board not in tracked or board not in known
                or target.source != "greenhouse" or target.status != "success"
            ):
                continue
            for job in target.jobs:
                if job.source_job_id in known[board]:
                    continue
                try:
                    first = _observation_time(job.raw_metadata.get("first_published"))
                    if (
                        first != job.posted_at
                        or not timedelta(0) <= report.persisted_at - first <= timedelta(hours=72)
                        or source_identity(str(job.canonical_url)) !=
                        ("greenhouse", board, job.source_job_id)
                        or job.source != "greenhouse" or job.source_board_id != board
                    ):
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                evidence["jobs"][job.id] = {
                    "board": board, "first_published": first.isoformat(),
                    "fingerprint": job.content_fingerprint,
                }
    return evidence


def confirmed_new(evidence, report, batch, action, snapshot):
    """Count only freshly confirmed normal deliveries; never expose links or IDs."""
    counts = dict.fromkeys(evidence["tracked"], 0)
    if (
        action != "released" or batch.status != "delivered"
        or report.replayed or report.local_authorization_holds
        or report.status not in {"success", "partial"} or snapshot is None
        or batch.delivered_at is None
        or not report.persisted_at <= snapshot.evaluated_at <= batch.assembled_at <= batch.delivered_at
    ):
        return counts
    jobs = {j.id: j for j in snapshot.jobs if j.id in evidence["jobs"]}
    for item in batch.items:
        proof = evidence["jobs"].get(item.representative_job_id)
        job = jobs.get(item.representative_job_id)
        if not proof or not job or proof["board"] not in counts:
            continue
        try:
            first = _observation_time(proof["first_published"])
        except (TypeError, ValueError, OverflowError):
            continue
        if (
            job.posted_at == first and job.content_fingerprint == proof["fingerprint"]
            and source_identity(str(job.canonical_url)) ==
            ("greenhouse", proof["board"], job.source_job_id)
            and timedelta(0) <= batch.delivered_at - first <= timedelta(hours=72)
        ):
            counts[proof["board"]] += 1
    return counts
