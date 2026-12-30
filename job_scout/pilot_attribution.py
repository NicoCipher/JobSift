"""Read-only, after-run attribution. No ATS, sheet, delivery or scheduling actions."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from job_scout.domain.models import UnknownEligibilityPolicy
from job_scout.posting_freshness import (
    OriginalPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.production_registry import CollectionShardManifest, load_production_registry
from job_scout.repeat_invalid_pilot import RESULT_CAP, allocations, budget_ok, check_receipts
from job_scout.shard_collection import ShardCollectionArtifact, validate_complete_artifact_set
from job_scout.shard_fanin import FanInReport, _artifact_set_sha
from job_scout.storage.postgres_connect import connect_postgres

MAX_CANDIDATES = 500


def replacement_jobs(proof, artifacts):
    """Only successful replacement observations; exclude exact ordinary duplicates."""
    routes = set(proof["replacement_routes"])
    ordinary = {job.id for a in artifacts for t in a.targets
                if t.target_identity not in routes for job in t.jobs}
    ordinary_urls = {str(job.canonical_url) for a in artifacts for t in a.targets
                     if t.target_identity not in routes for job in t.jobs}
    counts = {}
    jobs = {}
    for artifact in artifacts:
        for target in artifact.targets:
            if target.target_identity in routes:
                counts[target.target_identity] = {
                    "status": target.status.value, "normalized": len(target.jobs),
                }
                if target.status.value == "success":
                    for job in target.jobs:
                        if job.id not in ordinary and str(job.canonical_url) not in ordinary_urls:
                            jobs[job.id] = job
    if set(counts) != routes:
        raise ValueError("missing replacement artifacts")
    return counts, jobs


def eligible_counts(rows, jobs, batches, held, fan):
    """Count only evidence-backed, new, selectable groups, never a held identity."""
    regions = {region: set() for region in batches}
    delivered = {region: set() for region in batches}
    evaluated = set()
    held_ids = {x["job_id"] for x in held}
    held_urls = {x["canonical_url"] for x in held}
    held_groups = {x["group_id"] for x in held if x.get("group_id")}
    for row in rows:
        region = next((r for r, batch in batches.items() if row["batch_id"] == batch), None)
        if region is None:
            continue
        try:
            assembled = datetime.fromisoformat(row["assembled_at"])
            if assembled < fan.persisted_at:
                continue  # pre-existing/resumed batch is not evaluation evidence
            evaluated.add(region)
            job = jobs.get(row["job_id"])
            if (job is None or row["not_new"] or row["ordinary_overlap"]
                    or row["decision"] != "strong_match"
                    or row["disposition"] not in {"selected_representative", "outside_quota"}
                    or row["job_id"] in held_ids or row["canonical_url"] in held_urls
                    or row["group_id"] in held_groups
                    or row["canonical_url"] != str(job.canonical_url)
                    or row["fingerprint"] != job.content_fingerprint
                    or row["lifecycle"] not in {"new", "seen", "changed"}
                    or job.remote_status.value != "remote"
                    or job.apply_url is None
                    or job.apply_url.host not in {"jobs.ashbyhq.com", "ashbyhq.com"}
                    or not row["proof"]):
                continue
            first = datetime.fromisoformat(row["first_seen_at"])
            if not fan.collection_started_at <= first <= fan.persisted_at:
                continue
            proof = OriginalPublicationProof.model_validate(row["proof"])
            evaluated_at = datetime.fromisoformat(row["evaluated_at"])
            if evaluated_at < fan.collection_completed_at or evaluated_at > assembled:
                continue
            if delivery_posting_freshness_disposition(
                job=job, proof=proof, require_original_proof=True,
                max_age_hours=72, unknown_policy=UnknownEligibilityPolicy.REJECT,
                evaluated_at=evaluated_at,
            ) is not None:
                continue
            regions[region].add(row["group_id"])
            if row["delivered"]:
                delivered[region].add(row["group_id"])
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
    measured = {r: len(groups) if r in evaluated else None for r, groups in regions.items()}
    return {
        "verified_new": measured,
        "confirmed_delivered": {r: len(groups) if r in evaluated else None
                                for r, groups in delivered.items()},
        "unique_verified_groups": len(set().union(*regions.values())) if evaluated else None,
        "regions_evaluated": sorted(evaluated),
    }


def read_evidence(connection, *, jobs, batches, fan, replacement_routes):
    """Single bounded result, exact IDs/batches only, with no job payloads."""
    if len(jobs) > MAX_CANDIDATES or not 1 <= len(batches) <= 2:
        return None
    if not jobs:
        return []
    if sum(len(str(x).encode())+32 for x in
           [*jobs, *batches.values(), *replacement_routes, fan.run_id]) > 100_000:
        return None
    id_slots = ",".join("?" for _ in jobs)
    batch_slots = ",".join("?" for _ in batches)
    route_slots = ",".join("?" for _ in replacement_routes)
    # Unknown or malformed history timestamps must suppress rather than allow.
    row = connection.execute(f"""
        WITH evidence AS (
            SELECT b.batch_id,b.assembled_at,c.job_id,c.delivery_group_id AS group_id,
                   c.decision,c.disposition,j.canonical_url,j.content_fingerprint AS fingerprint,
                   j.first_seen_at,j.lifecycle,
                   b.request_json::jsonb->>'freshness_evaluated_at' AS evaluated_at,
                   (SELECT p FROM jsonb_array_elements(
                      COALESCE(NULLIF(b.request_json::jsonb->'original_publication_proofs',
                                      'null'::jsonb),'[]'::jsonb)) p
                    WHERE p->>'job_id'=j.id LIMIT 1) AS proof,
                   (EXISTS (SELECT 1 FROM job_identity_ledger h WHERE
                       (h.source=j.source AND h.source_board_id=j.source_board_id
                        AND h.source_job_id=j.source_job_id) OR h.canonical_url=j.canonical_url)
                    OR EXISTS (SELECT 1 FROM jobs old JOIN posting_delivery_groups pg
                        ON pg.job_id=old.id WHERE pg.group_id=c.delivery_group_id
                        AND old.id<>j.id)
                    OR EXISTS (SELECT 1 FROM historical_job_links h WHERE
                        h.normalized_url=j.canonical_url OR (h.source=j.source
                        AND h.source_board_id=j.source_board_id AND h.source_job_id=j.source_job_id))
                    OR EXISTS (SELECT 1 FROM destination_observed_links h WHERE
                        (h.normalized_url=j.canonical_url OR (h.source=j.source
                        AND h.source_board_id=j.source_board_id AND h.source_job_id=j.source_job_id))
                        AND CASE WHEN pg_input_is_valid(h.first_observed_at,'timestamptz')
                        THEN h.first_observed_at::timestamptz < ?::timestamptz ELSE true END)
                    OR EXISTS (SELECT 1 FROM group_deliveries gd WHERE gd.group_id=c.delivery_group_id
                        AND CASE WHEN pg_input_is_valid(gd.exported_at,'timestamptz')
                        THEN gd.exported_at::timestamptz < ?::timestamptz ELSE true END)
                   ) AS not_new,
                   EXISTS (SELECT 1 FROM inventory_run_jobs r
                     JOIN posting_delivery_groups pg ON pg.job_id=r.job_id
                     WHERE r.run_id=? AND pg.group_id=c.delivery_group_id
                     AND r.target_identity NOT IN ({route_slots})) AS ordinary_overlap,
                   (b.status='delivered' AND b.export_after_sha256 IS NOT NULL
                    AND EXISTS (SELECT 1 FROM daily_batch_items i WHERE i.batch_id=b.batch_id
                    AND i.representative_job_id=j.id AND i.delivery_group_id=c.delivery_group_id))
                     AS delivered
            FROM daily_batch_candidates c JOIN daily_batches b ON b.batch_id=c.batch_id
            JOIN jobs j ON j.id=c.job_id
            JOIN posting_delivery_groups g ON g.job_id=j.id AND g.group_id=c.delivery_group_id
            WHERE c.job_id IN ({id_slots}) AND b.batch_id IN ({batch_slots})
              AND EXISTS (SELECT 1 FROM inventory_run_jobs r WHERE r.run_id=? AND r.job_id=j.id)
        ), payload AS MATERIALIZED (
            SELECT COALESCE(jsonb_agg(to_jsonb(evidence)), '[]'::jsonb)::text AS body FROM evidence
        )
        SELECT CASE WHEN octet_length(body)<=? THEN body ELSE NULL END AS body FROM payload
    """, (fan.collection_started_at.isoformat(), fan.collection_started_at.isoformat(),
          fan.run_id, *replacement_routes, *jobs, *batches.values(), fan.run_id, RESULT_CAP)).fetchone()
    return json.loads(row["body"]) if row and row["body"] is not None else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan-dir", type=Path, required=True)
    parser.add_argument("--shards", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--fan-in", type=Path, required=True)
    parser.add_argument("--evidence-input", type=Path, required=True,
                        help="Exact run's logged US/EU batch IDs and four held identities")
    args = parser.parse_args()
    proof = json.loads((args.plan_dir / "repeat-invalid-pilot.json").read_text())
    manifest = CollectionShardManifest.model_validate_json(
        (args.plan_dir / "manifest.json").read_text()
    )
    if (proof["manifest_sha256"] != manifest.manifest_sha256
            or allocations(manifest, proof["replacement_routes"]) != proof["allocations"]):
        raise ValueError("pilot proof mismatch")
    charged = check_receipts(proof, args.receipts)
    artifacts = [ShardCollectionArtifact.model_validate_json(p.read_text())
                 for p in args.shards.glob("*.json")]
    validate_complete_artifact_set(
        registry=load_production_registry(args.plan_dir / "registry.json"),
        manifest=manifest, artifacts=artifacts,
    )
    counts, jobs = replacement_jobs(proof, artifacts)
    fan = FanInReport.model_validate_json(args.fan_in.read_text())
    if (fan.replayed or fan.shard_manifest_sha256 != manifest.manifest_sha256
            or fan.artifact_set_sha256 != _artifact_set_sha(artifacts)
            or fan.status == "failure"):
        raise ValueError("fan-in does not bind the original pilot")
    result = {"replaced": proof["displaced_routes"], "replacement_boards": counts,
              "charged_requests": charged, "replacement_only_candidates": len(jobs),
              "verification_status": "unmeasured"}
    inputs = json.loads(args.evidence_input.read_text())
    batches = inputs["batches"]
    held = inputs["held"]
    b = proof["binding"]
    spec = f'{b["run_number"]}:{b["sha"]}:{b["pin"]}'
    if (set(batches) <= {"US", "Europe"} and batches
            and len(set(batches.values())) == len(batches)
            and len(held) == 4 and len({x["job_id"] for x in held}) == 4
            and all(x["job_id"] and x["canonical_url"] and x.get("group_id") for x in held)
            and inputs["github_run_id"] == b["run_id"]
            and budget_ok(os.getenv("JOBSIFT_REPEAT_INVALID_REPORT_BUDGET"), spec, reporting=True)):
        # Exclude the four before any supplementary DB query.
        jobs = {k: j for k, j in jobs.items()
                if not any(k == x["job_id"] or str(j.canonical_url) == x["canonical_url"]
                           for x in held)}
        if jobs and len(jobs) <= MAX_CANDIDATES:
            from psycopg.rows import dict_row

            from job_scout.storage.postgres import PostgresConnection
            with connect_postgres("pilot_attribution", os.environ["NEON_DATABASE_URL"], row_factory=dict_row,
                                 connect_timeout=5) as raw:
                raw.execute("SET TRANSACTION READ ONLY")
                raw.execute("SET LOCAL statement_timeout = '10s'")
                rows = read_evidence(PostgresConnection(raw), jobs=jobs, batches=batches,
                                     fan=fan, replacement_routes=proof["replacement_routes"])
            if rows is not None:
                result.update(eligible_counts(rows, jobs, batches, held, fan))
                result["verification_status"] = "bounded_observed_evidence"
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
