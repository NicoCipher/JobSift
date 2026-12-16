"""Offline replay on a disposable local PostgreSQL 16+ database with JobSift schema."""

from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout import inventory_refresh as ir
from job_scout import yield_scheduling as ys
from job_scout.domain.models import Job, UnknownEligibilityPolicy
from job_scout.posting_freshness import (
    OriginalPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.search_brief import load_search_brief
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository

COUNTS = {"ashby": 146, "greenhouse": 118, "lever": 40, "smartrecruiters": 53, "workday": 25}
SHARDS = {"ashby": 8, "greenhouse": 6, "lever": 4, "smartrecruiters": 6, "workday": 25}
NOW = datetime(2026, 12, 16, 18, 25, tzinfo=UTC)

BASELINE = (
    """
SELECT j.id, CASE
    WHEN jsonb_typeof(decoded.payload)='object'
      AND COALESCE(jsonb_typeof(decoded.payload->'description_html'),'null') IN ('null','string')
    THEN (decoded.payload - 'description_html')::text
    ELSE j.payload_json
END AS payload_json
"""
    + ys._YIELD_PAYLOAD_FROM
    + """
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(j.payload_json,'jsonb') THEN j.payload_json::jsonb END AS payload
) decoded
ORDER BY j.id
"""
)


def targets():
    for source, count in COUNTS.items():
        for i in range(count):
            board = f"replay{source}{i:03}"
            coords = {"board": board}
            if source == "lever":
                coords = {"instance": "global", "site": board}
            if source == "workday":
                coords = {"host": board + ".invalid", "tenant": board, "site": "careers"}
            yield ProductionTarget(
                source=source,
                coordinates=coords,
                company_hint=board,
                target_identity=source + ":" + ":".join(coords.values()),
            )


def posting(t, i, posted):
    url = f"https://example.invalid/{t.company_hint}/{i}"
    return Job(
        id=f"{t.company_hint}-{i}",
        source=t.source,
        source_board_id=t.source_target().board_id,
        source_job_id=str(i),
        title="Sales Manager" if i == 5 else "Senior Software Engineer",
        company=t.company_hint,
        posted_at=posted,
        job_url=url,
        canonical_url=url,
        remote_status="remote",
        location_text="Remote US",
        eligible_countries={"United States"},
        content_fingerprint=f"body-{i}",
        discovered_at=NOW,
        last_seen_at=NOW,
        description_text="Build distributed web applications in Python. Remote US. "
        * 90,
    )


__all__ = ["migration_database"]


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable local CI service only",
)
def test_planning_replay(migration_database):
    repo = PostgresRepository(migration_database, initialized_only=True)
    store = InventoryRunStore(repo)
    with repo.connect() as c:
        assert not c.execute("SELECT 1 FROM inventory_runs LIMIT 1").fetchone()
        assert not c.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
    reg = ProductionSourceRegistry(
        registry_id="replay",
        targets=list(targets()),
        target_counts_by_source=COUNTS,
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
    )
    brief = load_search_brief(
        Path("config/search_briefs/taiwo_software_remote_us_v2.json")
    )
    tick = timedelta(microseconds=1)
    cutoff = NOW - timedelta(hours=72)

    def seed(name, at, items):
        store.create(run_id=name, plan_id="fixture", started_at=at)
        store.persist_jobs_and_finish(
            run_id=name,
            jobs=[j for _, j in items],
            memberships=items,
            status="success",
            completed_at=at,
            target_observations=[
                (key, key.split(":")[0], "success", at, at, 1, n, n, n, 0)
                for key, n in Counter(k for k, _ in items).items()
            ],
        )

    t = reg.targets[0]
    for index, dt in enumerate([cutoff - tick, cutoff, cutoff + tick]):
        seed(f"edge{index}", dt, [(t.target_identity, posting(t, 20 + index, dt))])
    when = NOW - timedelta(hours=1)
    day = when - timedelta(hours=24)
    dates = [
        None,
        day - tick,
        day,
        day + tick,
        cutoff,
        when,
        when.astimezone(timezone(timedelta(hours=-5))),
        when + timedelta(minutes=5),
        when + timedelta(minutes=5) + tick,
        cutoff - tick,
        cutoff + tick,
    ]
    items = [
        (target.target_identity, posting(target, i, date))
        for target in reg.targets
        for i, date in enumerate(dates)
    ]
    # Earlier observation at the cutoff must survive a later sighting of the same ID.
    items.append((t.target_identity, posting(t, 21, cutoff)))
    seed("recent", when, items)

    def replay(sql):
        decisions = []
        original = ys.match_job

        def record(job, profile):
            result = original(job, profile)
            decisions.append((job.id, result.decision.value))
            return result

        with mock.patch.object(
            ys, "_POSTGRES_YIELD_PAYLOAD_SQL", sql
        ), mock.patch.object(ys, "match_job", record):
            incremental = ir.snapshot_incremental_target_state(repo, reg)
            selection = ir.load_target_selection_state(repo, reg, now=NOW)
            signals = ys.load_target_yield_state(repo, reg, [brief], now=NOW)
            plan = ir.build_refresh_plan(
                registry=reg,
                cohort=499279,
                limits=dict(COUNTS, ashby=144, greenhouse=115),
                shards=SHARDS,
                selection_state=selection,
                yield_state=signals,
                incremental_target_state=incremental,
                yield_extra_budget=5,
            )
        return decisions, signals, plan

    before = replay(BASELINE)
    after = replay(ys._POSTGRES_YIELD_PAYLOAD_SQL)
    assert before == after
    decisions, _, (plan, _, _) = after
    assert (plan.total_targets, plan.total_shards) == (382, 49)
    assert len(plan.incremental_target_state) == 171
    assert [
        int(k.split("-")[-1])
        for k, _ in decisions
        if k.startswith(t.company_hint + "-")
    ] == [21, 22, 2, 3, 5, 6, 7]
    assert Counter(d for _, d in decisions) == {"strong_match": 1530, "reject": 382}
    assert plan.target_counts_by_source == COUNTS
    assert plan.shard_counts_by_source == SHARDS

    # Compare the exact same retained IDs and projected payload size separately.
    def projection(sql):
        with repo.connect() as c:
            rows = c.execute(sql, (cutoff.isoformat(),)).fetchall()
        return (
            {r["id"]: Job.model_validate_json(r["payload_json"]) for r in rows},
            sum(len(r["payload_json"].encode()) for r in rows),
        )

    baseline, old_size = projection(BASELINE)
    projected, new_size = projection(ys._POSTGRES_YIELD_PAYLOAD_SQL)
    assert new_size < old_size
    assert list(projected) == list(baseline)

    def gate(jobs, index, original_at):
        j = jobs[f"{t.company_hint}-{index}"]
        proof = (
            None
            if original_at is None
            else OriginalPublicationProof(
                job_id=j.id,
                source=j.source,
                board=j.source_board_id,
                provider_posting_id=j.source_job_id,
                canonical_url=str(j.canonical_url),
                content_fingerprint=j.content_fingerprint,
                authority="employer_verified_first_publication",
                evidence_ref="fixture",
                original_at=original_at,
                verified_at=NOW,
            )
        )
        return delivery_posting_freshness_disposition(
            job=j,
            proof=proof,
            require_original_proof=True,
            max_age_hours=72,
            unknown_policy=UnknownEligibilityPolicy.REJECT,
            evaluated_at=NOW,
        )

    for jobs in (baseline, projected):
        assert gate(jobs, 9, cutoff - tick) == "stale_posting"
        assert gate(jobs, 4, cutoff) is None
        assert gate(jobs, 10, cutoff + tick) is None
        assert gate(jobs, 0, None) == "posting_age_unknown"
        assert gate(jobs, 6, None) == "posting_age_unknown"
        # A fresh-looking repost with an older original must stay suppressed.
        assert gate(jobs, 6, cutoff - tick) == "stale_posting"
        assert gate(jobs, 21, cutoff) is None
    print(Counter(d for _, d in decisions), old_size, new_size)
