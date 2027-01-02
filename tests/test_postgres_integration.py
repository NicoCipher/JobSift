import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_daily_batch import CLIENT, finalize, history, posting, prepare, request, seed
from test_discovery_renewal_budget_runtime import exercise_renewal_selector
from test_health_candidate_read_limits import exercise_health_read_limits

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import BatchConflict, DailyBatchCounts, DailyBatchRequest
from job_scout.domain.models import Job, JobLifecycle, JobMatch, RuleIntent, SearchBrief
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.review_snapshot import review_snapshot
from job_scout.reviewed_greenhouse_seeds import REVIEWED_GREENHOUSE_CHECKED_AT
from job_scout.source_discovery import _queue_reviewed_greenhouse, candidate_from_url
from job_scout.sourcing_plan import (
    _POSTGRES_RUN_MATCH_INVENTORY_SQL,
    evaluate_inventory_run,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.migrate_to_postgres import migrate
from job_scout.storage.operator_state import OperatorStateStore
from job_scout.storage.postgres import PostgresConnection, PostgresRepository
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.historical_suppression_v1.greenhouse_evidence import (
    classify_greenhouse_history_peers,
)
from validation.historical_suppression_v1.replay import explain_historical_blocks

POSTGRES_URL = os.getenv("JOBSIFT_TEST_POSTGRES_URL", "").strip()


pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="JOBSIFT_TEST_POSTGRES_URL is required for Postgres integration tests",
)


def _bootstrap_schema(url: str) -> None:
    import psycopg

    root = Path(__file__).resolve().parents[1]
    schema = (root / "job_scout/storage/postgres_schema.sql").read_text()
    immutability = (
        root / "job_scout/storage/postgres_operator_immutability.sql"
    ).read_text()
    with psycopg.connect(url, autocommit=True) as connection:
        for statement in schema.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(immutability)


@pytest.fixture(scope="module")
def repository():
    _bootstrap_schema(POSTGRES_URL)
    return PostgresRepository(POSTGRES_URL)


def test_postgres_bulk_retention_prunes_without_losing_delivery_or_unresolved_state(
    migration_database,
):
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    old = now - timedelta(hours=73)
    recent = now - timedelta(hours=71)
    repository = PostgresRepository(migration_database)

    def posting(identifier: str, posted_at: datetime) -> Job:
        return Job(
            id=identifier,
            source="greenhouse",
            source_job_id=identifier,
            source_board_id="retention-board",
            title="Backend Engineer",
            company="Retention Test",
            employer_id="retention-test",
            description_text="A description that must be removed after retention.",
            description_html="<p>Retained identity only.</p>",
            job_url=f"https://retention.example/jobs/{identifier}",
            canonical_url=f"https://retention.example/jobs/{identifier}",
            posted_at=posted_at,
            discovered_at=now,
            last_seen_at=now,
            content_fingerprint=f"retention-{identifier}",
            raw_metadata={"source_payload": "large"},
        )

    deleted = posting("retention-delete", old)
    delivered = posting("retention-delivered", old)
    unresolved = posting("retention-unresolved", old)
    fresh = posting("retention-fresh", recent)
    non_incremental = posting("retention-workday", old).model_copy(
        update={"source": "workday", "source_board_id": "workday-retention-board"}
    )
    repository.upsert_jobs([deleted, delivered, unresolved, fresh, non_incremental])
    # Seed the retained identity as undelivered; pruning must promote it.
    repository.record_pruned_identities(
        [delivered],
        pruned_at=now - timedelta(minutes=1),
    )
    repository.mark_exported(
        delivered.id,
        "retention-client",
        "retention-destination",
    )

    with repository.connect() as connection:
        connection.execute(
            "INSERT INTO daily_batches "
            "(batch_id,generation_id,client_id,destination,idempotency_key,"
            "requested_quota,selected_count,shortfall,status,assembled_at,"
            "request_json,counts_json,dedupe_version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "retention-unresolved-batch",
                "retention-generation",
                "retention-client",
                "retention-destination",
                "retention-idempotency",
                1,
                0,
                1,
                "prepared",
                now.isoformat(),
                "{}",
                "{}",
                "retention-test",
            ),
        )
        connection.execute(
            "INSERT INTO daily_batch_candidates "
            "(batch_id,job_id,delivery_group_id,evidence_sha256,decision,disposition) "
            "VALUES (?,?,?,?,?,?)",
            (
                "retention-unresolved-batch",
                unresolved.id,
                "retention-unresolved-group",
                "a" * 64,
                "strong_match",
                "eligible",
            ),
        )

    result = repository.prune_stale_inventory(
        retention_hours=72,
        now=now,
    )

    assert result == {
        "deleted_jobs": 2,
        "compacted_jobs": 1,
        "deleted_delivered_candidates": 0,
        "skipped_unresolved": 1,
    }

    with repository.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id=?",
            (deleted.id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id=?",
            (non_incremental.id,),
        ).fetchone() is None
        delivered_row = connection.execute(
            "SELECT payload_json,lifecycle FROM jobs WHERE id=?",
            (delivered.id,),
        ).fetchone()
        assert delivered_row is not None
        compact = Job.model_validate_json(delivered_row["payload_json"])
        assert compact.description_text is None
        assert compact.description_html is None
        assert compact.raw_metadata == {}
        assert compact.offices == []
        assert delivered_row["lifecycle"] == JobLifecycle.CLOSED.value

        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id=?",
            (unresolved.id,),
        ).fetchone() is not None
        assert connection.execute(
            "SELECT 1 FROM daily_batch_candidates WHERE job_id=?",
            (unresolved.id,),
        ).fetchone() is not None
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id=?",
            (fresh.id,),
        ).fetchone() is not None

        ledger = {
            row["source_job_id"]: row["was_delivered"]
            for row in connection.execute(
                "SELECT source_job_id,was_delivered FROM job_identity_ledger"
            ).fetchall()
        }
        assert ledger == {
            deleted.source_job_id: 0,
            delivered.source_job_id: 1,
        }
        assert non_incremental.source_job_id not in ledger

        assert connection.execute(
            "SELECT COUNT(*) FROM delivery_keys WHERE job_id=?",
            (deleted.id,),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM posting_delivery_groups WHERE job_id=?",
            (deleted.id,),
        ).fetchone()[0] == 0


def test_postgres_supports_repeatable_read_review_snapshot(repository):
    with repository.connect() as connection:
        connection.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )
        row = connection.execute(
            "SELECT clock_timestamp()::text AS observed_at "
            "FROM jobsift_schema_metadata WHERE singleton=TRUE"
        ).fetchone()

    assert row is not None
    assert datetime.fromisoformat(row["observed_at"]).tzinfo is not None


def test_postgres_repository_preserves_scheduler_and_run_idempotency(repository):
    schedule = InventoryRefreshScheduleStore(repository, schedule_key="postgres-ci")
    now = datetime(2026, 10, 4, 9, 0, tzinfo=UTC)

    due = schedule.next_due(now=now)
    assert due.should_run is True
    assert due.cohort is not None
    assert schedule.mark_completed(cohort=due.cohort, completed_at=now) is True
    assert schedule.next_due(now=now).should_run is False

    runs = InventoryRunStore(repository)
    assert runs.create_if_absent(
        run_id="postgres-ci-run",
        plan_id="postgres-ci-plan",
        started_at=now,
    ) is True
    assert runs.create_if_absent(
        run_id="postgres-ci-run",
        plan_id="postgres-ci-plan",
        started_at=now,
    ) is False
    runs.finish(run_id="postgres-ci-run", status="success", completed_at=now)
    assert runs.get("postgres-ci-run").status == "success"



def test_postgres_repository_persists_20k_jobs_in_one_batch(repository):
    now = datetime(2026, 10, 6, 2, 0, tzinfo=UTC)
    jobs = [
        Job(
            id=f"capacity-20k-{index}",
            source="greenhouse",
            source_job_id=f"capacity-20k-{index}",
            source_board_id="capacity-20k-board",
            title="Software Engineer",
            company="Capacity Test",
            description_text="Build reliable production software.",
            job_url=f"https://capacity.example.com/jobs/{index}",
            canonical_url=f"https://capacity.example.com/jobs/{index}",
            discovered_at=now,
            last_seen_at=now,
            content_fingerprint=f"capacity-fingerprint-{index}",
        )
        for index in range(20_000)
    ]

    states = repository.upsert_jobs(jobs)

    assert len(states) == 20_000
    assert set(states.values()) == {JobLifecycle.NEW}
    with repository.connect() as connection:
        jobs_count = connection.execute(
            "SELECT COUNT(*) AS count FROM jobs WHERE source_board_id=?",
            ("capacity-20k-board",),
        ).fetchone()["count"]
        groups_count = connection.execute(
            "SELECT COUNT(*) AS count FROM posting_delivery_groups g "
            "JOIN jobs j ON j.id=g.job_id WHERE j.source_board_id=?",
            ("capacity-20k-board",),
        ).fetchone()["count"]
        keys_count = connection.execute(
            "SELECT COUNT(*) AS count FROM delivery_keys k "
            "JOIN jobs j ON j.id=k.job_id WHERE j.source_board_id=?",
            ("capacity-20k-board",),
        ).fetchone()["count"]

    assert int(jobs_count) == 20_000
    assert int(groups_count) == 20_000
    assert int(keys_count) == 20_000

def test_postgres_bulk_group_merge_preserves_sorted_delivery_precedence(repository):
    now = datetime(2026, 10, 6, 3, 0, tzinfo=UTC)
    jobs = [
        Job(
            id=f"capacity-merge-{suffix}",
            source="greenhouse",
            source_job_id=f"capacity-merge-{suffix}",
            source_board_id="capacity-merge-board",
            title="Software Engineer",
            company="Capacity Merge",
            description_text="Build reliable production software.",
            job_url=f"https://capacity.example.com/merge/{suffix}",
            canonical_url=f"https://capacity.example.com/merge/{suffix}",
            discovered_at=now,
            last_seen_at=now,
            content_fingerprint=f"capacity-merge-fingerprint-{suffix}",
        )
        for suffix in ("a", "b")
    ]
    repository.upsert_jobs(jobs)

    with repository.connect() as connection:
        rows = connection.execute(
            "SELECT job_id,group_id FROM posting_delivery_groups "
            "WHERE job_id IN (?,?) ORDER BY job_id",
            tuple(job.id for job in jobs),
        ).fetchall()
        groups = {row["job_id"]: row["group_id"] for row in rows}
        assert len(set(groups.values())) == 2

        root_group = "capacity-merge-root"
        connection.execute(
            "INSERT OR IGNORE INTO delivery_groups (id) VALUES (?)",
            (root_group,),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO group_deliveries "
            "(group_id,client_id,destination,job_id,exported_at) "
            "VALUES (?,?,?,?,?)",
            [
                (
                    groups[job.id],
                    "capacity-merge-client",
                    "capacity-merge-destination",
                    job.id,
                    now.isoformat(),
                )
                for job in jobs
            ],
        )
        expected_old_group = min(groups.values())
        expected_job_id = next(
            job_id
            for job_id, group_id in groups.items()
            if group_id == expected_old_group
        )

        repository._merge_delivery_groups_bulk_in_connection(
            connection,
            {
                group_id: root_group
                for group_id in groups.values()
            },
        )

        delivery = connection.execute(
            "SELECT job_id FROM group_deliveries "
            "WHERE group_id=? AND client_id=? AND destination=?",
            (
                root_group,
                "capacity-merge-client",
                "capacity-merge-destination",
            ),
        ).fetchone()
        assert delivery is not None
        assert delivery["job_id"] == expected_job_id

        posting_groups = connection.execute(
            "SELECT DISTINCT group_id FROM posting_delivery_groups "
            "WHERE job_id IN (?,?)",
            tuple(job.id for job in jobs),
        ).fetchall()
        assert [row["group_id"] for row in posting_groups] == [root_group]
        old_groups = connection.execute(
            "SELECT COUNT(*) AS count FROM delivery_groups WHERE id IN (?,?)",
            tuple(groups.values()),
        ).fetchone()
        assert int(old_groups["count"]) == 0


def test_postgres_adapter_supports_parameterized_table_detection(repository):
    with repository.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            ("daily_batches",),
        ).fetchone()
    assert row is not None


def test_operator_outcome_rows_remain_immutable(repository):
    with repository.connect() as connection:
        connection.execute(
            "INSERT INTO operator_outcome_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "postgres-ci-event",
                "postgres-ci-client",
                "posting",
                "job",
                "applied",
                1,
                "system",
                "postgres-ci",
                "2026-10-04T09:00:00+00:00",
                "record_outcome",
                "key",
                "sha",
                "postgres-ci",
                "{}",
            ),
        )

    with (
        pytest.raises(sqlite3.DatabaseError, match="immutable"),
        repository.connect() as connection,
    ):
        connection.execute(
            "UPDATE operator_outcome_events SET value=? WHERE event_id=?",
            ("not_applied", "postgres-ci-event"),
        )


def test_operator_outcome_tables_reject_truncate(repository):
    with (
        pytest.raises(sqlite3.DatabaseError, match="immutable"),
        repository.connect() as connection,
    ):
        connection.execute("TRUNCATE operator_outcome_events CASCADE")

    with (
        pytest.raises(sqlite3.DatabaseError, match="immutable"),
        repository.connect() as connection,
    ):
        connection.execute("TRUNCATE operator_outcome_imports")


@pytest.fixture()
def migration_database():
    import psycopg

    name = "jobsift_migration_ci"
    base = POSTGRES_URL.rsplit("/", 1)[0]
    url = f"{base}/{name}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        connection.execute(f'CREATE DATABASE "{name}"')
    _bootstrap_schema(url)
    try:
        yield url
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_postgres_run_matching_projects_only_unused_payload_fields(migration_database, tmp_path):
    now = datetime(2026, 12, 14, tzinfo=UTC)
    old = now - timedelta(hours=73)
    cutoff = now - timedelta(hours=72)
    jobs = [
        posting(
            n,
            posted_at=cutoff if n == 0 else now,
            description_html="<p>" + "x" * 4096 + "</p>",
            raw_metadata={"provider_evidence": "y" * 512},
        )
        for n in range(250)
    ]
    jobs[1] = jobs[1].model_copy(update={"raw_metadata": {"nul": chr(0)}})
    jobs[2] = jobs[2].model_copy(update={"title": "Sales Manager"})
    pg = PostgresRepository(migration_database)
    sqlite = SQLiteRepository(tmp_path / "run-matching.sqlite3")
    brief = SearchBrief(
        client_id="job-39-run-match",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    run_id = "egress-run"
    matches = []
    for repo in (sqlite, pg):
        repo.upsert_jobs(jobs)
        store = InventoryRunStore(repo)
        store.create(run_id=run_id, plan_id="fixture", started_at=now)
        store.create(run_id="other-run", plan_id="fixture", started_at=now)
        store.add_jobs(run_id=run_id, target_identity="greenhouse:acme", jobs=jobs[:-1])
        store.add_jobs(run_id=run_id, target_identity="greenhouse:alias", jobs=jobs[:1])
        store.add_jobs(run_id="other-run", target_identity="greenhouse:acme", jobs=jobs[-1:])
        store.finish(run_id=run_id, status="success", completed_at=now)
        with repo.connect() as connection:
            connection.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?", (jobs[3].id,))
            connection.execute(
                "INSERT OR REPLACE INTO job_retention_evidence (job_id,posted_at) VALUES (?,?)",
                (jobs[4].id, old.isoformat()),
            )
        report = evaluate_inventory_run(
            repository=repo,
            run_id=run_id,
            brief=brief,
            retention_hours=72,
            evaluated_at=now,
            match_scope_id="fixture-scope",
        )
        with repo.connect() as connection:
            scoped = connection.execute(
                "SELECT * FROM scoped_job_matches ORDER BY job_id"
            )
            outcomes = [tuple(row) for row in scoped]
        matches.append((report.model_dump(), outcomes))

    assert matches[0] == matches[1]
    assert report.total_evaluated == 247
    assert report.total_rejected == 1

    with pg.connect() as connection:
        baseline = connection.execute(
            "SELECT DISTINCT j.id,j.payload_json,j.first_seen_at,"
            "e.posted_at AS retention_posted_at FROM inventory_run_jobs r "
            "JOIN jobs j ON j.id=r.job_id "
            "LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
            "WHERE r.run_id=? AND j.lifecycle!='closed' ORDER BY j.id",
            (run_id,),
        ).fetchall()
        reduced = connection.execute(_POSTGRES_RUN_MATCH_INVENTORY_SQL, (run_id,)).fetchall()
        assert [row["id"] for row in reduced] == [row["id"] for row in baseline]
        raw = {row["id"]: row["payload_json"] for row in baseline}
        projected = {row["id"]: row["payload_json"] for row in reduced}
        assert projected[jobs[1].id] == raw[jobs[1].id]
        assert "description_html" in json.loads(raw[jobs[0].id])
        assert "description_html" not in json.loads(projected[jobs[0].id])
        assert "raw_metadata" not in json.loads(projected[jobs[0].id])
        raw_bytes = sum(len(payload.encode()) for payload in raw.values())
        projected_bytes = sum(len(payload.encode()) for payload in projected.values())
        print(f"Run matcher PostgreSQL result payloads: {raw_bytes:,} to {projected_bytes:,} B")
        assert projected_bytes < raw_bytes / 3

        malformed = json.loads(raw[jobs[0].id])
        malformed["raw_metadata"] = []
        connection.execute(
            "UPDATE jobs SET payload_json=? WHERE id=?",
            (json.dumps(malformed), jobs[0].id),
        )

    with pytest.raises(ValidationError, match="raw_metadata"):
        evaluate_inventory_run(
            repository=pg, run_id=run_id, brief=brief, retention_hours=72, evaluated_at=now,
        )


def test_postgres_reviewed_greenhouse_first_probe_holds_alias_and_expired_proof(
    migration_database,
):
    store = SourceDiscoveryStore(PostgresRepository(migration_database))
    reviewed = REVIEWED_GREENHOUSE_CHECKED_AT
    result = _queue_reviewed_greenhouse(store, base_target_identities=set(), current=reviewed)
    assert result["queued_candidates"] == 5

    alias_url = "https://job-boards.greenhouse.io/KeEbO/jobs/123456"
    candidate = candidate_from_url(alias_url)
    assert candidate is not None
    store.observe_candidate(
        **candidate,
        discovery_source="fixture-ordinary",
        crawl_id="fixture-ordinary",
        query_id="fixture-ordinary",
        captured_at="20261214170000",
        discovered_url=alias_url,
        observed_at=reviewed,
    )
    picked = store.health_candidates(
        now=reviewed, limit=10, reviewed_baseline_matches={"greenhouse:turnkeycareers"},
    )
    assert {row["target_identity"] for row in picked} == {
        "greenhouse:KeEbO", "greenhouse:caylent", "greenhouse:coalition", "greenhouse:datagrail",
    }
    expired = store.health_candidates(now=reviewed + timedelta(hours=48), limit=10)
    assert [row["target_identity"] for row in expired] == ["greenhouse:KeEbO"]
    assert store.admitted_targets(now=reviewed) == []


def test_postgres_review_avoids_duplicate_frozen_exports(migration_database, monkeypatch):
    class Sheet:
        def sheet_metadata(self, _spreadsheet_id):
            return [{"sheet_id": 1, "title": "Jobs"}]

        def read_rows(self, _spreadsheet_id, _tab):
            return [["URL"]]

    repo = PostgresRepository(migration_database)
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="review-transfer",
        destination_id="jobs",
        display_name="Transfer test",
        spreadsheet="test123",
        tab_name="Jobs",
        column_mapping={"Job Link": "URL"},
        gateway=Sheet(),
    )
    profile = ClientDeliveryProfileStore(repo).upsert(
        client_id=destination.client_id,
        destination_id=destination.destination_id,
        sourcing_plan_id="transfer-test",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="UTC",
    )
    now = datetime.now(UTC)
    jobs = [
        posting(
            n,
            company=f"Company {n}",
            title=f"Support Engineer {n}",
            posted_at=now,
            description_text="é" * 2048,
        )
        for n in range(100)
    ]
    repo.upsert_jobs(jobs)
    repo.save_matches([
        JobMatch(
            job_id=job.id,
            client_id=profile.client_id,
            decision="strong_match",
            evaluated_at=now,
            matcher_version="test",
        )
        for job in jobs
    ])
    ids = tuple(job.id for job in jobs)
    store = DailyBatchStore(repo)
    batch = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=profile.client_id,
            destination=destination.logical_uri,
            destination_id=profile.destination_id,
            destination_config_sha256=destination.config_sha256,
            idempotency_key="review-transfer",
            requested_quota=len(jobs),
            include_needs_review=True,
            evidence_scope_id="review-transfer",
            evaluation_id="review-transfer",
            candidate_job_ids=ids,
            evidence_sha256=store.evidence_digest(profile.client_id, ids),
        ),
    )
    assert batch.selected_count == len(jobs)

    execute = PostgresConnection.execute
    before = True
    measurements = []

    def trace(connection, statement, parameters=()):
        if before and statement.startswith("SELECT ordinal,delivery_group_id,representative_job_id,"):
            statement = "SELECT * FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal"
        cursor = execute(connection, statement, parameters)
        if not statement.startswith("SELECT") or "FROM daily_batch_items" not in statement:
            return cursor
        fetchall = cursor.fetchall
        columns = {column.name for column in cursor.description}

        def measured_fetchall():
            rows = fetchall()
            measurements.append((
                "export_row_json" in columns,
                sum(len(str(value).encode()) for row in rows for value in row),
            ))
            return rows

        cursor.fetchall = measured_fetchall
        return cursor

    monkeypatch.setattr(PostgresConnection, "execute", trace)
    profile_id = delivery_profile_control_id(profile.client_id, profile.destination_id)
    original = review_snapshot(repo, profile_id=profile_id, batch_id=batch.batch_id)
    old_measurements = measurements.copy()
    before = False
    measurements.clear()
    current = review_snapshot(repo, profile_id=profile_id, batch_id=batch.batch_id)
    original.pop("observed_at")
    current.pop("observed_at")
    assert current == original
    assert current["safe_to_release"]
    assert [has_export for has_export, _ in old_measurements] == [True, True, True]
    assert [has_export for has_export, _ in measurements] == [False, False, True]
    old_bytes = sum(size for _, size in old_measurements)
    new_bytes = sum(size for _, size in measurements)
    assert old_bytes - new_bytes > 2 * len(jobs) * 4096
    print(f"Review item query result bytes: {old_bytes:,} to {new_bytes:,} B")


def test_postgres_review_batch_and_auto_transition_share_storage_guard(migration_database):
    class Sheet:
        def sheet_metadata(self, _spreadsheet_id):
            return [{"sheet_id": 1, "title": "Jobs"}]

        def read_rows(self, _spreadsheet_id, _tab):
            return [["URL"]]

    repo = PostgresRepository(migration_database)
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="mode-test",
        destination_id="jobs",
        display_name="Mode test",
        spreadsheet="test123",
        tab_name="Jobs",
        column_mapping={"Job Link": "URL"},
        gateway=Sheet(),
    )
    profiles = ClientDeliveryProfileStore(repo)
    profile = profiles.upsert(
        client_id=destination.client_id,
        destination_id=destination.destination_id,
        sourcing_plan_id="mode-test",
        daily_quota=5,
        status="active",
        delivery_mode="review",
        timezone="UTC",
    )
    batches = DailyBatchStore(repo)
    request = DailyBatchRequest(
        client_id=profile.client_id,
        destination=destination.logical_uri,
        destination_id=profile.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="review-mode",
        requested_quota=1,
        include_needs_review=True,
        evidence_scope_id="review-mode",
        evaluation_id="review-mode",
        candidate_job_ids=(),
        evidence_sha256=batches.evidence_digest(profile.client_id, ()),
    )
    batch = prepare_daily_batch(repository=repo, request=request)
    with pytest.raises(BatchConflict, match="review-mode batch is unresolved"):
        profiles.update_controls(profile, delivery_mode="auto")
    assert profiles.get(profile.client_id, profile.destination_id) == profile
    assert batches.get(batch.batch_id) == batch

    batches.discard_prepared(batch.batch_id, expected_generation_id=batch.generation_id)
    assert profiles.update_controls(profile, delivery_mode="auto").delivery_mode == "auto"
    with pytest.raises(BatchConflict, match="Reload the delivery profile"):
        prepare_daily_batch(repository=repo, request=request)
    assert batches.recover_unresolved(profile.client_id, destination.logical_uri) is None


def test_verified_sqlite_to_postgres_migration_preserves_rows_and_identity_sequences(
    tmp_path,
    migration_database,
):
    import psycopg

    source_path = tmp_path / "source.sqlite3"
    source = SQLiteRepository(source_path)

    InventoryRunStore(source)
    InventoryRefreshScheduleStore(source, schedule_key="migration-ci")
    SourceDiscoveryStore(source)
    DailyBatchStore(source)
    ClientSheetDestinationStore(source)
    ClientDeliveryProfileStore(source)
    OperatorStateStore(source)

    now = datetime(2026, 10, 4, 9, 0, tzinfo=UTC)
    InventoryRunStore(source).create_if_absent(
        run_id="migration-run",
        plan_id="migration-plan",
        started_at=now,
    )
    InventoryRefreshScheduleStore(source, schedule_key="migration-ci").next_due(now=now)
    SourceDiscoveryStore(source).set_cursor(
        discovery_source="migration",
        query_id="q1",
        crawl_id="crawl-1",
        page=0,
        pages=1,
        updated_at=now,
    )
    with source.connect() as connection:
        connection.execute(
            "INSERT INTO collection_runs "
            "(source,target,started_at,completed_at,status,metrics_json,errors_json) "
            "VALUES (?,?,?,?,?,?,?)",
            ("greenhouse", "migration", now.isoformat(), now.isoformat(), "success", "{}", "[]"),
        )
        connection.execute(
            "INSERT INTO historical_imports VALUES (?,?,?,?,?,?)",
            ("import-1", "client-1", "sha", now.isoformat(), "test", 1),
        )
        connection.execute(
            "INSERT INTO historical_job_links "
            "(import_id,client_id,original_url,normalized_url,source,source_board_id,"
            "source_job_id,title,company,operator_status,source_sheet,source_row,imported_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "import-1",
                "client-1",
                "https://example.com/1",
                "https://example.com/1",
                "greenhouse",
                "board",
                "job-1",
                "Engineer",
                "Example",
                "unknown",
                "Sheet1",
                1,
                now.isoformat(),
            ),
        )

    result = migrate(
        source_database=source_path,
        destination_url=migration_database,
    )

    assert result["verified"] is True
    assert result["tables"]["inventory_runs"]["rows"] == 1
    assert result["tables"]["historical_job_links"]["rows"] == 1
    assert result["tables"]["source_discovery_cursors"]["rows"] == 1

    with psycopg.connect(migration_database, autocommit=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM inventory_runs WHERE run_id='migration-run'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM source_discovery_cursors "
            "WHERE discovery_source='migration' AND query_id='q1'"
        ).fetchone()[0] == 1
        next_id = connection.execute(
            "INSERT INTO historical_job_links "
            "(import_id,client_id,original_url,normalized_url,source,source_board_id,"
            "source_job_id,title,company,operator_status,source_sheet,source_row,imported_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (
                "import-1",
                "client-1",
                "https://example.com/2",
                "https://example.com/2",
                "greenhouse",
                "board",
                "job-2",
                "Engineer II",
                "Example",
                "unknown",
                "Sheet1",
                2,
                now.isoformat(),
            ),
        ).fetchone()[0]
        assert next_id > 1


def test_batch_review_reads_from_explicit_postgres_backend(repository, monkeypatch):
    request = DailyBatchRequest(
        client_id="postgres-review-client",
        destination="postgres-review-destination",
        idempotency_key="postgres-review-key",
        requested_quota=1,
        evidence_scope_id="postgres-review-scope",
        evaluation_id="postgres-review-eval",
        candidate_job_ids=(),
        evidence_sha256="0" * 64,
    )
    counts = DailyBatchCounts(
        candidate_postings=0,
        match_eligible_postings=0,
        needs_review_postings=0,
        rejected_postings=0,
        match_eligible_groups=0,
        historically_suppressed_groups=0,
        previously_delivered_groups=0,
        duplicate_postings_collapsed=0,
        fresh_eligible_groups=0,
        selected_groups=0,
    )
    with repository.connect() as connection:
        connection.execute(
            "INSERT INTO daily_batches "
            "(batch_id,generation_id,client_id,destination,idempotency_key,"
            "requested_quota,selected_count,shortfall,status,assembled_at,"
            "request_json,counts_json,dedupe_version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "postgres-review-batch",
                "postgres-review-generation",
                request.client_id,
                request.destination,
                request.idempotency_key,
                1,
                0,
                1,
                "prepared",
                "2026-10-04T09:00:00+00:00",
                request.model_dump_json(),
                counts.model_dump_json(),
                "test-dedupe",
            ),
        )

    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
    monkeypatch.setenv("NEON_DATABASE_URL", POSTGRES_URL)
    result, rows = DailyBatchStore.review_readonly(
        "/tmp/should-not-be-opened.sqlite3",
        "postgres-review-batch",
    )

    assert result.batch_id == "postgres-review-batch"
    assert result.status == "prepared"
    assert result.selected_count == 0
    assert rows == []


def test_postgres_stale_schedule_recovery_persists_audit_without_touching_runs(repository):
    schedule = InventoryRefreshScheduleStore(repository, schedule_key="postgres-recovery-ci")
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    first = schedule.next_due(now=now)
    assert first.cohort is not None
    assert schedule.mark_completed(cohort=first.cohort, completed_at=now) is True

    recovery_at = now + timedelta(hours=48)
    result = schedule.recover_stale_backlog(
        now=recovery_at,
        max_lag_hours=24,
    )

    assert result["recovered"] is True
    assert result["skipped_cohorts"] == 47
    with repository.connect() as connection:
        audit = connection.execute(
            "SELECT schedule_key,previous_completed_cohort,resumed_before_cohort,"
            "skipped_cohorts,reason FROM inventory_refresh_schedule_recovery_audit "
            "WHERE schedule_key=?",
            ("postgres-recovery-ci",),
        ).fetchone()
    assert audit is not None
    assert audit["previous_completed_cohort"] == first.cohort
    assert audit["resumed_before_cohort"] == first.cohort + 48
    assert audit["skipped_cohorts"] == 47
    assert audit["reason"] == "stale_backlog"



def test_postgres_bulk_upsert_skips_payload_rewrite_for_timestamp_only_observation(repository):
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    job = Job(
        id="payload-churn-test",
        source="greenhouse",
        source_job_id="payload-churn-test",
        source_board_id="payload-churn-board",
        title="Backend Engineer",
        company="Payload Churn Test",
        description_text="Stable description",
        job_url="https://payload-churn.example/jobs/1",
        canonical_url="https://payload-churn.example/jobs/1",
        content_fingerprint="stable-fingerprint",
        discovered_at=now,
        last_seen_at=now,
        raw_metadata={"provider_field": "stable"},
    )
    repository.upsert_jobs([job])

    with repository.connect() as connection:
        before = connection.execute(
            "SELECT payload_json,last_seen_at,last_verified_at FROM jobs WHERE id=?",
            (job.id,),
        ).fetchone()
    assert before is not None
    original_payload = before["payload_json"]
    original_payload_data = json.loads(original_payload)
    assert "discovered_at" not in original_payload_data
    assert "last_seen_at" not in original_payload_data

    later = now + timedelta(hours=1)
    seen = job.model_copy(update={"discovered_at": later, "last_seen_at": later})
    assert repository.upsert_jobs([seen]) == {job.id: JobLifecycle.SEEN}

    with repository.connect() as connection:
        after_seen = connection.execute(
            "SELECT payload_json,last_seen_at,last_verified_at FROM jobs WHERE id=?",
            (job.id,),
        ).fetchone()
    assert after_seen is not None
    assert after_seen["payload_json"] == original_payload
    assert datetime.fromisoformat(after_seen["last_seen_at"]) == later
    assert datetime.fromisoformat(after_seen["last_verified_at"]) > datetime.fromisoformat(
        before["last_verified_at"]
    )

    changed_without_fingerprint_change = Job.model_validate(
        {
            **seen.model_dump(),
            "apply_url": "https://apply.payload-churn.example/jobs/1",
        }
    )
    repository.upsert_jobs([changed_without_fingerprint_change])

    with repository.connect() as connection:
        after_change = connection.execute(
            "SELECT payload_json FROM jobs WHERE id=?",
            (job.id,),
        ).fetchone()
    assert after_change is not None
    refreshed = Job.model_validate_json(after_change["payload_json"])
    assert str(refreshed.apply_url) == "https://apply.payload-churn.example/jobs/1"


def test_postgres_lean_inventory_preserves_matching_and_batch(migration_database, tmp_path):
    from job_scout.domain.models import RemoteStatus, SearchBrief, WorkModeRule
    from job_scout.sourcing_plan import (
        RecentInventorySnapshot,
        evaluate_recent_inventory,
        load_recent_inventory_snapshot,
    )

    repo = PostgresRepository(migration_database)
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    body = "Build Python services. Experience with Python is required."
    template = Job(
        id="eligible",
        source="greenhouse",
        source_job_id="eligible",
        source_board_id="projection-board",
        title="Software Engineer",
        company="Projection QA",
        description_text=body,
        description_html="<p>Must remain in storage.</p>" * 1200,
        job_url="https://example.com/eligible",
        canonical_url="https://example.com/eligible",
        posted_at=now - timedelta(hours=1),
        discovered_at=now,
        last_seen_at=now,
        remote_status=RemoteStatus.REMOTE,
        content_fingerprint="projection-qa",
        raw_metadata={"banner": "not matching evidence" * 1000},
    )

    def variant(id_, **changes):
        return Job.model_validate(
            {
                **template.model_dump(),
                "id": id_,
                "source_job_id": id_,
                "job_url": f"https://example.com/{id_}",
                "canonical_url": f"https://example.com/{id_}",
                **changes,
            }
        )

    rows = [
        template,
        variant("reviewable", remote_status=RemoteStatus.UNKNOWN),
        variant("nonmatching", description_text="No required skill here."),
        variant("old", posted_at=now - timedelta(hours=73)),
        variant("closed"),
        variant("unknown-age", posted_at=None),
    ]
    repo.upsert_jobs(rows)
    with repo.connect() as connection:
        connection.execute("UPDATE jobs SET lifecycle='closed' WHERE id='closed'")
        # Reproduce the old full-record read independently.
        full_rows = connection.execute(
            "SELECT j.payload_json FROM jobs j "
            "LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
            "WHERE j.lifecycle!='closed' AND "
            "COALESCE(NULLIF(e.posted_at,''), "
            "NULLIF(j.payload_json::jsonb->>'posted_at',''), "
            "j.first_seen_at)::timestamptz >= ?::timestamptz ORDER BY j.id",
            ((now - timedelta(hours=72)).isoformat(),),
        ).fetchall()
    full = RecentInventorySnapshot(
        evaluated_at=now, retention_hours=72,
        jobs=tuple(Job.model_validate_json(row["payload_json"]) for row in full_rows),
    )
    lean = load_recent_inventory_snapshot(repository=repo, evaluated_at=now)

    assert [job.id for job in lean.jobs] == [
        "eligible", "nonmatching", "reviewable", "unknown-age"
    ]
    assert [j.model_dump(exclude={"description_html", "raw_metadata"}, exclude_unset=True) for j in lean.jobs] == [
        j.model_dump(exclude={"description_html", "raw_metadata"}, exclude_unset=True) for j in full.jobs
    ]
    assert all(j.description_html is None and j.raw_metadata == {} for j in lean.jobs)
    assert sum(len(job.model_dump_json()) for job in lean.jobs) < (
        sum(len(job.model_dump_json()) for job in full.jobs) // 10
    )
    brief = SearchBrief(
        client_id="projection-client",
        target_roles=["Software Engineer"],
        work_mode=WorkModeRule(modes=[RemoteStatus.REMOTE], intent="must", unknown_policy="review"),
        must_have_terms=["Python"],
    )
    outcomes = []
    for label, snapshot in (("full", full), ("projected", lean), ("direct", None)):
        report, ids = evaluate_recent_inventory(
            repository=repo,
            brief=brief,
            evaluated_at=now,
            match_scope_id="projection-revision",
            snapshot=snapshot,
        )
        evidence_sha256 = DailyBatchStore(repo).evidence_digest(
            brief.client_id, ids, match_scope_id="projection-revision"
        )
        request = DailyBatchRequest(
            client_id=brief.client_id,
            destination=str(tmp_path / f"{label}.csv"),
            requested_quota=3,
            idempotency_key=label,
            evidence_scope_id="projection-evidence",
            evaluation_id=label,
            candidate_job_ids=ids,
            evidence_sha256=evidence_sha256,
            match_scope_id="projection-revision",
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=now,
        )
        result = prepare_daily_batch(repository=repo, request=request)
        outcomes.append((report, ids, evidence_sha256, result.counts, result.items))

    assert outcomes[0] == outcomes[1] == outcomes[2]
    assert outcomes[0][1] == ("eligible", "reviewable", "unknown-age")
    assert [item.representative_job_id for item in outcomes[0][-1]] == ["eligible"]
    with repo.connect() as connection:
        stored = connection.execute("SELECT payload_json FROM jobs WHERE id='eligible'").fetchone()
    assert stored["payload_json"] == full_rows[0]["payload_json"]
    assert json.loads(stored["payload_json"])["description_html"] == template.description_html
    assert json.loads(stored["payload_json"])["raw_metadata"] == template.raw_metadata


@pytest.mark.parametrize(
    ("field", "bad_value"), [("raw_metadata", []), ("description_html", 7)]
)
def test_postgres_lean_inventory_does_not_hide_invalid_omitted_fields(
    migration_database, field, bad_value
):
    from pydantic import ValidationError

    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    repo = PostgresRepository(migration_database)
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    job = Job(
        id="invalid-field",
        source="greenhouse",
        source_job_id="invalid-field",
        source_board_id="projection-board",
        title="Software Engineer",
        company="Projection QA",
        job_url="https://example.com/invalid-field",
        canonical_url="https://example.com/invalid-field",
        posted_at=now,
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint="invalid-field",
    )
    repo.upsert_job(job)
    payload = job.model_dump(mode="json")
    payload[field] = bad_value
    with repo.connect() as connection:
        connection.execute(
            "UPDATE jobs SET payload_json=? WHERE id=?", (json.dumps(payload), job.id)
        )

    with pytest.raises(ValidationError, match=field):
        load_recent_inventory_snapshot(repository=repo, evaluated_at=now)


def test_postgres_lean_inventory_keeps_jsonb_incompatible_payload(migration_database):
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    repo = PostgresRepository(migration_database)
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    job = Job(
        id="escaped-nul",
        source="greenhouse",
        source_job_id="escaped-nul",
        source_board_id="projection-board",
        title="Software Engineer",
        company="Projection QA",
        job_url="https://example.com/escaped-nul",
        canonical_url="https://example.com/escaped-nul",
        posted_at=now,
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint="escaped-nul",
        raw_metadata={"provider_value": "before\x00after"},
    )
    repo.upsert_job(job)
    # The old read trusts separate retention evidence without requiring a
    # JSONB cast of a provider payload that is valid for the Python model.
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO job_retention_evidence (job_id,posted_at) VALUES (?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET posted_at=excluded.posted_at",
            (job.id, now.isoformat()),
        )

    snapshot = load_recent_inventory_snapshot(repository=repo, evaluated_at=now)

    assert len(snapshot.jobs) == 1
    assert snapshot.jobs[0].id == job.id
    assert snapshot.jobs[0].raw_metadata == job.raw_metadata


@pytest.mark.parametrize("age", [None, 1, 73])
def test_postgres_shared_snapshot_keeps_cutoff_without_jsonb_or_retention_evidence(
    migration_database, age
):
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    repo = PostgresRepository(migration_database)
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    job = Job(
        id="legacy-escaped-nul",
        source="greenhouse",
        source_job_id="legacy-escaped-nul",
        source_board_id="projection-board",
        title="Software Engineer",
        company="Projection QA",
        job_url="https://example.com/legacy-escaped-nul",
        canonical_url="https://example.com/legacy-escaped-nul",
        posted_at=None if age is None else now - timedelta(hours=age),
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint="legacy-escaped-nul",
        raw_metadata={"provider_value": "before\x00after"},
    )
    repo.upsert_job(job)
    with repo.connect() as connection:
        connection.execute("DELETE FROM job_retention_evidence WHERE job_id=?", (job.id,))

    snapshot = load_recent_inventory_snapshot(repository=repo, evaluated_at=now)
    assert [value.id for value in snapshot.jobs] == ([] if age == 73 else [job.id])
    if snapshot.jobs:
        assert snapshot.jobs[0].posted_at == job.posted_at
        assert snapshot.jobs[0].raw_metadata == job.raw_metadata


def test_postgres_deferred_hpe_preserves_retained_identity_and_commits_healthy_jobs(
    migration_database,
):
    from test_hpe_degraded_delivery import _input

    from job_scout.collectors.workday import HPE_BOARD_ID
    from job_scout.shard_fanin import persist_shard_artifacts
    from job_scout.storage.inventory_runs import latest_hpe_observation

    at = datetime.now(UTC)
    repo = PostgresRepository(migration_database)
    registry, manifest, artifacts, rows = _input(12, at=at)
    hpe = rows[HPE_BOARD_ID]
    repo.upsert_job(hpe)
    report = persist_shard_artifacts(
        repository=repo, registry=registry, manifest=manifest, artifacts=artifacts,
        invalidated_identities=[("workday", HPE_BOARD_ID, hpe.source_job_id)],
        now=lambda: at, allow_hpe_deferral=True,
    )
    assert report.status == "partial" and report.hpe_deferred
    assert set(InventoryRunStore(repo).job_ids(report.run_id)) == {rows["a"].id, rows["b"].id}
    with repo.connect() as connection:
        assert latest_hpe_observation(connection)["status"] == "partial"
        assert connection.execute(
            "SELECT lifecycle FROM jobs WHERE id=?", (hpe.id,)
        ).fetchone()[0] != "closed"


@pytest.mark.parametrize(
    "mode", ("append", "status", "same_url_other_writer", "visibility_shift")
)
def test_registered_sheet_interleaving(mode, migration_database):
    from test_client_sheet_destinations import CLIENT, FakeClientSheet, prepared, register

    from job_scout.domain.daily_batch import RetryableDestinationConflict
    from job_scout.orchestration.daily_batch import finalize_daily_batch

    class Sheet(FakeClientSheet):
        second_read_stale = False
        counted_reads = 0

        def read_table_rows(self, *args):
            if self.second_read_stale:
                self.counted_reads += 1
                if self.counted_reads == 2:
                    return [self.values[0].copy()]
            return super().read_table_rows(*args)

    repo = PostgresRepository(migration_database)
    gateway = Sheet()
    batch = prepared(repo, register(repo, gateway))
    args = {
        "repository": repo, "batch_id": batch.batch_id, "sheets_gateway": gateway,
    }

    def journal():
        with repo.connect() as conn:
            return tuple(conn.execute(
                "SELECT export_before_sha256,export_after_sha256,delivered_at "
                "FROM daily_batches WHERE batch_id=?", (batch.batch_id,),
            ).fetchone())

    def ledger():
        with repo.connect() as conn:
            return tuple(conn.execute(
                "SELECT (SELECT count(*) FROM group_deliveries WHERE client_id=?) AS groups,"
                " (SELECT count(*) FROM exports WHERE client_id=?) AS exports",
                (CLIENT, CLIENT),
            ).fetchone())

    gateway.uncertain = True
    assert finalize_daily_batch(**args).status == "failed"
    assert gateway.append_calls == 1 and len(gateway.values) == 2
    before = journal()
    assert before[0] and before[1] and before[0] != before[1] and before[2] is None
    assert ledger() == (0, 0)

    if mode == "append":
        gateway.values.append(
            ["An unrelated job", "Another", "https://another.example/jobs/2", "", "", "", ""]
        )
    elif mode == "same_url_other_writer":
        # A visible exact URL is not proof this writer appended it.
        gateway.values[1][5] = "not-this-batch"
    elif mode == "status":
        # Client-controlled status is intentionally excluded from the digest.
        gateway.values[1][4] = "Reviewed by client"
    else:
        gateway.second_read_stale = True

    if mode in {"append", "same_url_other_writer"}:
        with pytest.raises(RetryableDestinationConflict, match="journaled append is not confirmed"):
            finalize_daily_batch(**args, reconcile_only=True)
        result = finalize_daily_batch(**args)
        assert result.status == "failed" and "differs from both journal states" in result.error
        assert journal() == before and ledger() == (0, 0)
    else:
        result = finalize_daily_batch(**args)
        assert result.status == "delivered" and ledger() == (1, 1)
        assert journal()[:2] == before[:2] and journal()[2] is not None
        if mode == "status":
            assert gateway.values[1][4] == "Reviewed by client"
        else:
            assert gateway.counted_reads == 1
    assert gateway.append_calls == 1


_replay_snapshot = datetime.now(UTC)
_replay_root = "https://job-boards.greenhouse.io/acme/jobs/"
_replay_template = (
    "Support production services, debug application behavior, and review operating alarms. " * 12
)
shared_application = "https://boards.greenhouse.io/acme/jobs/999"


def _replay_post(public, description, *, shared=False, date=_replay_snapshot):
    return posting(
        public,
        description_text=description,
        country="United States",
        remote_status="remote",
        posted_at=date,
        job_url=_replay_root + str(public),
        canonical_url=_replay_root + str(public),
        **({"apply_url": shared_application} if shared else {}),
    )


def _replay_official(public, inner, requisition):
    return {
        "id": public,
        "internal_job_id": inner,
        "requisition_id": requisition,
        "absolute_url": _replay_root + str(public),
    }


def test_historical_transitive_peers_are_not_released(migration_database, tmp_path):
    repo = PostgresRepository(migration_database)
    new = _replay_post(101, _replay_template)
    bridge = _replay_post(102, _replay_template, shared=True, date=_replay_snapshot - timedelta(days=2))
    old = _replay_post(
        103,
        "Different contents and cadence. " * 20,
        shared=True,
        date=_replay_snapshot - timedelta(days=45),
    )
    path = tmp_path / "no-export.csv"
    seed(repo, [new, bridge, old])
    groups = [repo.delivery_group_id(job.id) for job in (new, bridge, old)]
    assert len(set(groups)) == 1
    history(repo, old)
    # A second scoped exact observance identifies the intermediate blocker.
    repo.observe_destination_links(
        client_id=CLIENT, destination=str(path), links=[str(bridge.canonical_url)]
    )
    selected = prepare(repo, request(repo, path, [new], idempotency_key="transitive"))
    assert selected.selected_count == 0
    with repo.connect() as conn:
        counts = explain_historical_blocks(
            conn, batch_id=selected.batch_id, client_id=CLIENT, destination=str(path)
        )
    assert counts["group_only"] == 1 and counts["direct_import"] == counts["direct_observed"] == 0
    args = {
        "board": "acme",
        "candidate_id": 101,
        "peer_ids": (102, 103),
        "assembled_at": _replay_snapshot,
        "original_publications": {int(j.source_job_id): j.posted_at for j in (new, bridge, old)},
        "direct_history": False,
        "delivered_group": False,
        "history_complete": True,
    }
    exact = {
        101: _replay_official(101, 901, "R-1"),
        102: _replay_official(102, 902, "R-2"),
        103: _replay_official(103, 903, "R-3"),
    }
    assert (
        classify_greenhouse_history_peers(**args, official_details=exact)
        == "possible_template_collision"
    )
    assert (
        classify_greenhouse_history_peers(
            **args, official_details={key: exact[key] for key in [101, 102]}
        )
        == "unresolved"
    )
    assert (
        classify_greenhouse_history_peers(
            **args, official_details={**exact, 103: _replay_official(103, 901, "R-1")}
        )
        == "protected"
    )
    assert (
        not path.exists()
        and [repo.delivery_group_id(job.id) for job in (new, bridge, old)] == groups
    )


def test_late_peer_history_aborts_before_append(migration_database, tmp_path):
    repo = PostgresRepository(migration_database)
    new = _replay_post(101, _replay_template)
    old = _replay_post(102, _replay_template, date=_replay_snapshot - timedelta(days=45))
    path = tmp_path / "never-write.csv"
    seed(repo, [new, old])
    first = prepare(repo, request(repo, path, [new], quota=1, idempotency_key="before-import"))
    assert first.selected_count == 1
    history(repo, old)
    result = finalize(repo, first)
    assert result.status == "failed" and "evidence or delivery state changed" in result.error
    assert not path.exists()
    with repo.connect() as conn:
        assert conn.execute("SELECT count(*) FROM exports").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM group_deliveries").fetchone()[0] == 0


def test_postgres_repeat_invalid_is_a_bounded_read_only_planner_hint(migration_database):
    from job_scout import inventory_refresh

    repo = PostgresRepository(migration_database)
    SourceDiscoveryStore(repo)
    store = InventoryRunStore(repo)
    registry = inventory_refresh.load_production_registry(
        Path("config/source_registries/production_active_v1.json")
    )
    targets = [target for target in registry.targets if target.source == "greenhouse"][:2]
    invalid, healthy = (target.target_identity for target in targets)
    scoped = registry.model_copy(update={
        "registry_id": "invalid-postgres-fixture",
        "targets": targets,
        "target_counts_by_source": {"greenhouse": 2},
    })
    now = datetime(2026, 12, 14, 5, tzinfo=UTC)
    attempts = [
        (timedelta(days=2), "invalid_target", invalid),
        (timedelta(days=1), "invalid_target", invalid),
        (timedelta(hours=4), "success", healthy),
        (timedelta(hours=1), "invalid_target", invalid),
    ]
    for index, (age, status, identity) in enumerate(attempts):
        completed = now - age
        started = completed - timedelta(seconds=1)
        run = f"invalid-postgres-{index}"
        store.create(run_id=run, plan_id="fixture", started_at=started)
        store.persist_jobs_and_finish(
            run_id=run,
            jobs=[],
            memberships=[],
            target_observations=[
                (identity, "greenhouse", status, started, completed, 100, 0, 0, 0, 0)
            ],
            status="success" if status == "success" else "partial",
            completed_at=completed,
        )

    def select(at, *, opt_in=False):
        state = inventory_refresh.load_target_selection_state(
            repo, scoped, defer_repeated_invalid_targets=opt_in, now=at
        )
        assert state[invalid]["last_observed_at"] is None
        selected = inventory_refresh.history_aware_registry(
            scoped, cohort=1, limits={"greenhouse": 1}, selection_state=state
        )
        assert selected.target_counts_by_source == {"greenhouse": 1}
        return selected.targets[0].target_identity

    def evidence():
        with repo.connect() as connection:
            return tuple(tuple(row) for row in connection.execute(
                "SELECT * FROM inventory_target_observations ORDER BY run_id,target_identity"
            ).fetchall())

    before = evidence()
    assert select(now) == invalid
    assert select(now, opt_in=True) == healthy
    assert select(now + timedelta(hours=5), opt_in=True) == healthy
    assert select(
        now + timedelta(hours=11) - timedelta(microseconds=1), opt_in=True
    ) == healthy
    assert select(now + timedelta(hours=11), opt_in=True) == invalid
    assert evidence() == before

    with repo.connect() as connection:
        connection.execute(
            "UPDATE inventory_target_observations SET started_at=? "
            "WHERE run_id=? AND target_identity=?",
            ("not-a-timestamp", "invalid-postgres-3", invalid),
        )
    assert select(now, opt_in=True) == invalid


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires the standard disposable PostgreSQL CI service",
)
def test_postgres_discovery_renewal_budget_is_identical_to_sqlite(migration_database):
    exercise_renewal_selector(SourceDiscoveryStore(PostgresRepository(migration_database)))


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires the standard disposable PostgreSQL CI service",
)
def test_postgres_discovery_health_read_limits(migration_database, monkeypatch):
    measurements = exercise_health_read_limits(
        SourceDiscoveryStore(PostgresRepository(migration_database)), monkeypatch, size=30,
    )
    assert measurements["urgent_full"][0:2] == (90, 31)


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires the standard dedicated disposable PostgreSQL CI service",
)
def test_postgres_reviewed_claim_is_durable_but_does_not_fence_legacy_writers(migration_database):
    from validation.reviewed_greenhouse_claim_v1.exercise import exercise_durable_claim

    exercise_durable_claim(migration_database)


def test_real_fanin_repeat_transfers_no_full_job_payloads(migration_database, monkeypatch):
    from test_shard_fanin import NOW, _artifact, _registry

    from job_scout.production_registry import build_shard_manifest
    from job_scout.shard_fanin import persist_shard_artifacts

    repo = PostgresRepository(migration_database)
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    writes = []
    original = PostgresConnection.executemany

    def record(connection, statement, parameters):
        values = list(parameters)
        if statement.startswith(("INSERT INTO jobs ", "UPDATE jobs SET canonical_url=")):
            writes.append((statement, values))
        return original(connection, statement, values)

    monkeypatch.setattr(PostgresConnection, "executemany", record)

    def run(observed):
        return persist_shard_artifacts(
            repository=repo, registry=registry, manifest=manifest,
            artifacts=[_artifact(registry, manifest, shard.shard_id, observed_at=observed)
                       for shard in manifest.shards], now=lambda: observed + timedelta(minutes=1),
        )

    first = run(NOW)
    assert first.status == "success"
    assert len(writes) == 1 and writes[0][0].startswith("INSERT INTO jobs ")
    assert len(writes[0][1]) == 2
    first_bytes = sum(len(str(v).encode()) for row in writes[0][1] for v in row)
    writes.clear()
    latest = NOW + timedelta(hours=1)
    second = run(latest)
    assert second.status == "success" and second.run_id != first.run_id
    assert second.metrics.inventory_memberships == first.metrics.inventory_memberships == 2
    assert len(writes) == 1 and writes[0][0].startswith("UPDATE jobs SET canonical_url=")
    assert len(writes[0][1]) == 2
    repeat_bytes = sum(len(str(v).encode()) for row in writes[0][1] for v in row)
    assert repeat_bytes < first_bytes
    with repo.connect() as connection:
        rows = connection.execute("SELECT id,last_seen_at,payload_json FROM jobs ORDER BY id").fetchall()
        assert len(rows) == 2
        assert all(datetime.fromisoformat(row["last_seen_at"]) == latest for row in rows)
        assert all(Job.model_validate_json(row["payload_json"]).description_text for row in rows)


def test_headcount_direct_job_and_fanin_share_postgres_observation_guard(migration_database, monkeypatch):
    import httpx
    from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
    from test_shard_fanin import _artifact, _registry

    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.headcountlabs_verify import persist_admitted_verified_leads
    from job_scout.production_registry import build_shard_manifest
    from job_scout.shard_fanin import persist_shard_artifacts

    monkeypatch.setenv("JOBSIFT_HEADCOUNTLABS_ENABLED", "true")
    repo = PostgresRepository(migration_database)
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    url = "https://job-boards.greenhouse.io/a/jobs/123"
    lead = extract_headcountlabs_lead(
        _hcl_record("direct", url, "greenhouse"),
        region="us", allowed_countries={"US"}, brief=US_BRIEF,
    )
    def handler(request):
        assert request.url.path == "/v1/boards/a/jobs/123"
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": url,
            "location": {"name": "Remote, United States"},
            "content": "<p>Remote US software engineer role.</p>",
            "first_published": (NOW - timedelta(hours=6)).isoformat(),
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def direct():
            return persist_admitted_verified_leads(
                [lead], repository=repo, brief=US_BRIEF, now=NOW, client=client,
                approved_companies={"greenhouse:a": "Alpha"},
            )
        assert direct()["persisted_jobs"] == 1
        older = [_artifact(registry, manifest, manifest.shards[0].shard_id,
                           observed_at=NOW - timedelta(hours=1), empty_board="a")]
        persist_shard_artifacts(
            repository=repo, registry=registry, manifest=manifest, artifacts=older,
            now=lambda: NOW+timedelta(minutes=3),
            invalidated_identities=[("greenhouse", "a", "123")],
        )
        with repo.connect() as connection:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id='123'").fetchone()
            assert row["lifecycle"] != "closed"
            connection.execute("BEGIN IMMEDIATE")
            repo._compact_invalidated_identities_in_connection(
                connection, [("greenhouse", "a", "123")],
                invalidated_at=NOW + timedelta(minutes=1),
            )
        assert direct()["persisted_jobs"] == 0
        with repo.connect() as connection:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id='123'").fetchone()
            assert row["lifecycle"] == "closed"


def test_postgres_retained_board_observation_updates_scalars_without_reopening(migration_database):
    repo = PostgresRepository(migration_database)
    store = InventoryRunStore(repo)
    start = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    refreshed = start + timedelta(minutes=20)
    jobs = [
        Job(
            id=f"retained-{pid}", source="greenhouse", source_board_id="compact-board",
            source_job_id=pid, title="Software Engineer", company="Example",
            job_url=f"https://boards.greenhouse.io/compact-board/jobs/{pid}",
            canonical_url=f"https://boards.greenhouse.io/compact-board/jobs/{pid}",
            description_text="Software Engineering" * 200,
            posted_at=start, discovered_at=start, last_seen_at=start, content_fingerprint=f"fp-{pid}",
        )
        for pid in ("101", "102")
    ]
    repo.upsert_jobs(jobs)
    with repo.connect() as c:
        c.execute("UPDATE jobs SET lifecycle='closed',last_verified_at=? WHERE id=?", (
            (refreshed + timedelta(minutes=1)).isoformat(), "retained-102",
        ))
        old = c.execute("SELECT payload_json FROM jobs WHERE id='retained-101'").fetchone()["payload_json"]
    assert store.create_if_absent(run_id="retained-run", plan_id="retained-plan", started_at=start)
    gaps = set()
    store.persist_jobs_and_finish(
        run_id="retained-run", jobs=[], memberships=[],
        retained_memberships=[
            ("greenhouse:compact-board", "greenhouse", "compact-board", pid, refreshed)
            for pid in ("101", "102", "103")
        ],
        retained_gaps=gaps, status="success", completed_at=refreshed,
    )
    assert gaps == {("greenhouse", "compact-board")}
    assert store.get("retained-run").status == "partial"
    assert store.job_ids("retained-run") == ("retained-101",)
    with repo.connect() as c:
        live = c.execute("SELECT payload_json,last_seen_at FROM jobs WHERE id='retained-101'").fetchone()
        closed = c.execute("SELECT lifecycle,last_verified_at FROM jobs WHERE id='retained-102'").fetchone()
    assert live["payload_json"] == old
    assert datetime.fromisoformat(live["last_seen_at"]) == refreshed
    assert closed["lifecycle"] == "closed"
    assert datetime.fromisoformat(closed["last_verified_at"]) > refreshed


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub PostgreSQL",
)
@pytest.mark.parametrize("already_appended", [False, True])
def test_native_greenhouse_invalid_old_link_cannot_fresh_append(migration_database, monkeypatch, already_appended):
    from test_daily_batch import (
        test_greenhouse_old_prepared_unsafe_link_never_fresh_appends_but_confirmed_recovery_stays_exact,
    )

    repo = PostgresRepository(migration_database, initialized_only=True)
    test_greenhouse_old_prepared_unsafe_link_never_fresh_appends_but_confirmed_recovery_stays_exact(
        repo, monkeypatch, already_appended,
    )


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub PostgreSQL",
)
@pytest.mark.parametrize("exercise", ["collision", "sticky_and_final", "delivered_group_witness", "confirmed_sheet_recovery", "group_witness_hold", "late_group_witness_hold"])
def test_postgres_greenhouse_exact_pair_hold_parity(migration_database, tmp_path, exercise):
    import test_greenhouse_pair_hold as cases

    repo = PostgresRepository(migration_database)
    function = getattr(cases, "exercise_" + exercise)
    if exercise in {"confirmed_sheet_recovery", "late_group_witness_hold"}:
        function(repo)
    else:
        function(repo, tmp_path)



def test_postgres_operator_delivered_count_projects_only_frozen_link(migration_database):
    from test_operator_snapshot import exercise_delivered_today_projection

    exercise_delivered_today_projection(PostgresRepository(migration_database))


def test_postgres_operator_receipt_delivery_report(migration_database):
    from test_operator_snapshot import exercise_receipt_delivery_report

    exercise_receipt_delivery_report(PostgresRepository(migration_database))


def test_postgres_operator_legacy_receipt_report_preserves_count(migration_database):
    from test_operator_snapshot import exercise_receipt_delivery_report

    from job_scout.operator_snapshot import snapshot

    # migration_database creates/drops an isolated temporary database. Model
    # the observed older schema after seeding actual frozen delivery evidence.
    repo = PostgresRepository(migration_database)
    exercise_receipt_delivery_report(repo)
    with repo.connect() as connection:
        connection.execute("ALTER TABLE daily_batches DROP COLUMN purpose")
        assert not any(
            row["name"] == "purpose"
            for row in connection.execute("PRAGMA table_info(daily_batches)").fetchall()
        )
    state = snapshot(PostgresRepository(migration_database, initialized_only=True))
    assert len(state["profiles"]) == 1
    profile = state["profiles"][0]
    assert profile["delivered_today"] == 4
    assert profile["receipt_confirmed_links"] == 0
    assert profile["receipt_report_complete"] is False


def test_postgres_warm_destination_observations(migration_database, monkeypatch):
    from test_warm_destination_observations import exercise_warm_destination_observations

    exercise_warm_destination_observations(PostgresRepository(migration_database), monkeypatch)


def test_postgres_concurrent_destination_observations(migration_database):
    from test_warm_destination_observations import exercise_concurrent_destination_observations

    exercise_concurrent_destination_observations(PostgresRepository(migration_database))


def test_postgres_matcher_projection_retains_exact_lever_attendance_and_saved_receipt(migration_database, tmp_path):
    from test_lever_public_requirements_review import _NOW
    from test_matcher_projection_attendance import (
        _brief_with_signal,
        _evaluate_and_prepare,
        _fixture_jobs,
    )
    from test_yield_scheduling import _small_greenhouse_registry

    from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
    from job_scout.production_registry import ProductionTarget
    from job_scout.sourcing_plan import load_recent_inventory_snapshot
    from job_scout.yield_scheduling import _POSTGRES_YIELD_PAYLOAD_SQL, load_target_yield_state

    jobs = _fixture_jobs()
    brief = _brief_with_signal()
    target = ProductionTarget(source="lever", target_identity="lever:global:fixturecompany",
                              coordinates={"instance": "global", "site": "fixturecompany"}, company_hint="Synthetic Example")
    registry = _small_greenhouse_registry(1).model_copy(update={"targets": [target], "target_counts_by_source": {"lever": 1}})
    outcomes = []
    run_id = "attendance-projection-run"
    for label, repo in (("sqlite", SQLiteRepository(tmp_path / "attendance.sqlite3")), ("pg", PostgresRepository(migration_database))):
        store = InventoryRunStore(repo)
        store.create(run_id=run_id, plan_id="fixture", started_at=_NOW)
        store.persist_jobs_and_finish(
            run_id=run_id, jobs=jobs, memberships=[(target.target_identity, job) for job in jobs],
            target_observations=[(target.target_identity, target.source, "success", _NOW, _NOW, 100, len(jobs), len(jobs), len(jobs), 1)],
            status="success", completed_at=_NOW,
        )
        recent = load_recent_inventory_snapshot(repository=repo, evaluated_at=_NOW)
        batch = _evaluate_and_prepare(repo, brief, recent, _NOW, tmp_path, label)
        run = evaluate_inventory_run(repository=repo, run_id=run_id, brief=brief, retention_hours=72,
                                     evaluated_at=_NOW, match_scope_id="attendance-run")
        with repo.connect() as connection:
            matches = [tuple(row) for row in connection.execute(
                "SELECT * FROM scoped_job_matches WHERE match_scope_id=? ORDER BY job_id", ("attendance-run",),
            ).fetchall()]
        signals = load_target_yield_state(repo, registry, [brief], now=_NOW)
        outcomes.append((batch, run.model_dump(), matches, signals))
        if label == "pg":
            assert next(job for job in recent.jobs if job.id == jobs[0].id).raw_metadata == {LEVER_PUBLIC_ATTENDANCE_KEY: True}
            assert all("unused_provider_payload" not in job.raw_metadata for job in recent.jobs)
            with repo.connect() as connection:
                # Compare the former run-scoped HTML-only projection against
                # the new query's actual result bytes in disposable PG.
                old = connection.execute(
                    "SELECT (j.payload_json::jsonb - 'description_html')::text AS payload_json FROM jobs j "
                    "JOIN (SELECT DISTINCT job_id FROM inventory_run_jobs WHERE run_id=?) r ON r.job_id=j.id ORDER BY j.id", (run_id,),
                ).fetchall()
                lean = connection.execute(_POSTGRES_RUN_MATCH_INVENTORY_SQL, (run_id,)).fetchall()
                yielded = connection.execute(_POSTGRES_YIELD_PAYLOAD_SQL, ((_NOW-timedelta(hours=72)).isoformat(),)).fetchall()
                old_bytes = sum(len(row["payload_json"].encode()) for row in old)
                lean_bytes = sum(len(row["payload_json"].encode()) for row in lean)
                print(f"Actual disposable PostgreSQL matcher payload bytes: {old_bytes:,} -> {lean_bytes:,}")
                assert lean_bytes < old_bytes / 5
                assert next(json.loads(row["payload_json"]) for row in yielded if row["id"] == jobs[0].id)["raw_metadata"] == {LEVER_PUBLIC_ATTENDANCE_KEY: True}
                assert all("unused_provider_payload" not in row["payload_json"] for row in yielded)
    assert outcomes[0] == outcomes[1]
    assert outcomes[1][0][1] == tuple(sorted(job.id for job in jobs[1:]))
    assert len(outcomes[1][0][-1]) == 2
    assert outcomes[1][-1][target.target_identity].eligible_fresh_jobs == 2


def test_postgres_committed_ashby_inventory_health_reuse(migration_database):
    from test_ashby_inventory_health_reuse import exercise_committed_ashby_reuse

    exercise_committed_ashby_reuse(PostgresRepository(migration_database))


def test_postgres_committed_smartrecruiters_inventory_health_reuse(migration_database):
    from test_smartrecruiters_inventory_health_reuse import exercise_committed_smartrecruiters_reuse

    exercise_committed_smartrecruiters_reuse(PostgresRepository(migration_database))


def test_postgres_committed_greenhouse_inventory_health_reuse(migration_database):
    from test_greenhouse_inventory_health_reuse import exercise_committed_greenhouse_reuse

    exercise_committed_greenhouse_reuse(PostgresRepository(migration_database))


def test_postgres_health_admission_observations_are_monotonic(migration_database):
    from test_source_discovery import exercise_monotonic_health

    exercise_monotonic_health(SourceDiscoveryStore(PostgresRepository(migration_database)))


def test_postgres_frozen_row_projection_preserves_lost_append_receipt(migration_database, monkeypatch):
    from test_daily_batch import FakeSheets
    from test_frozen_row_projection import RecordedRows, logical_bytes, prepare_fixture, read_kind

    from job_scout.orchestration.daily_batch import finalize_daily_batch

    repository = PostgresRepository(migration_database)
    batch = prepare_fixture(repository, size=25)
    trace = []
    original = PostgresConnection.execute

    def record(connection, statement, parameters=()):
        cursor = original(connection, statement, parameters)
        kind = read_kind(statement)
        if kind is None:
            return cursor
        values = cursor.fetchall()
        trace.append((kind, len(values), logical_bytes(values), values))
        return RecordedRows(values)

    monkeypatch.setattr(PostgresConnection, "execute", record)
    gateway = FakeSheets()
    gateway.uncertain = True
    failed = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert failed.status == "failed" and gateway.append_calls == 1
    assert [entry[:2] for entry in trace] == [("capture", 25), ("projected", 25)]
    assert trace[1][2] < trace[0][2] // 10
    import hashlib

    assert [
        (*tuple(row)[:5], hashlib.sha256(row[5].encode("utf-8")).hexdigest())
        for row in trace[0][3]
    ] == [tuple(row) for row in trace[1][3]]
    journal = DailyBatchStore(repository).export_journal(batch.batch_id)
    image = [row.copy() for row in gateway.values]
    trace.clear()
    recovered = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert recovered.status == "delivered" and gateway.append_calls == 1
    assert gateway.values == image
    assert DailyBatchStore(repository).export_journal(batch.batch_id) == journal
    assert [entry[:2] for entry in trace] == [("full", 25)]


def test_verified_destination_rebind_holds_unresolved_append(migration_database):
    from test_unresolved_destination_rebind import FakeSheets, register, setup

    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.domain.daily_batch import BatchConflict
    from job_scout.orchestration.daily_batch import finalize_daily_batch
    from job_scout.storage.daily_batches import DailyBatchStore

    repo = PostgresRepository(migration_database)
    gateway = FakeSheets()
    old, batch, journal = setup(repo, gateway)
    with pytest.raises(BatchConflict, match="reconcile the unresolved"):
        register(repo, gateway, "newfixture")
    assert ClientSheetDestinationStore(repo).get(old.client_id, old.destination_id) == old
    assert DailyBatchStore(repo).export_journal(batch.batch_id) == journal
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway).status == "delivered"
    assert gateway.appends == ["oldfixture"]
    assert register(repo, gateway, "newfixture").config_sha256 != old.config_sha256


def test_postgres_compact_core_marker_survives_projection_and_ordinary_upsert(migration_database):
    from test_lever_public_requirements_review import _NOW
    from test_matcher_projection_attendance import _brief_with_signal, _fixture_jobs

    from job_scout.compact_core_proof import MARKER, compact_observation, requires_compact_proof
    from job_scout.domain.models import MatchDecision
    from job_scout.matching.matcher import match_job
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    repo = PostgresRepository(migration_database)
    _, original, ordinary = _fixture_jobs()
    brief = _brief_with_signal()
    previous_ordinary = match_job(ordinary, brief).decision
    compact = compact_observation(original, "fixture-compact")
    repo.upsert_jobs([compact, ordinary])
    snapshot = load_recent_inventory_snapshot(repository=repo, evaluated_at=_NOW)
    projected = {job.id: job for job in snapshot.jobs}
    assert projected[compact.id].raw_metadata == {MARKER: True}
    assert match_job(projected[compact.id], brief).decision is MatchDecision.REJECT
    assert match_job(projected[ordinary.id], brief).decision is previous_ordinary
    assert repo.select_deliveries([original], brief.client_id, "fixture") == []
    repo.upsert_jobs([original])
    with repo.connect() as c:
        retained = Job.model_validate_json(c.execute(
            "SELECT payload_json FROM jobs WHERE id=?", (compact.id,),
        ).fetchone()[0])
    assert requires_compact_proof(retained) and retained.description_text is None
    assert match_job(retained, brief).decision is MatchDecision.REJECT


def test_postgres_equivalent_file_plan_update_is_exact_and_idempotent(migration_database):
    from test_delivery_profiles import register

    repo = PostgresRepository(migration_database)
    destination = register(repo, client="fixture-cap-client")
    profiles = ClientDeliveryProfileStore(repo)
    profile = profiles.upsert(
        client_id=destination.client_id, destination_id=destination.destination_id,
        sourcing_plan_id="fixture-v2", daily_quota=100, status="active",
        delivery_mode="auto", timezone="UTC",
    )
    prepared = ClientDeliveryProfileStore(
        PostgresRepository(migration_database, initialized_only=True)
    )
    after = prepared.update_equivalent_file_plan(profile, new_plan_id="fixture-v4")
    assert after.sourcing_plan_id == "fixture-v4"
    assert prepared.get(profile.client_id, profile.destination_id) == after
    assert after.model_dump(exclude={"sourcing_plan_id", "updated_at"}) == profile.model_dump(
        exclude={"sourcing_plan_id", "updated_at"}
    )
    assert prepared.update_equivalent_file_plan(after, new_plan_id="fixture-v4") == after
    with pytest.raises(BatchConflict, match="changed"):
        prepared.update_equivalent_file_plan(profile, new_plan_id="fixture-v3")


def test_postgres_common_crawl_budget_rolls_back_only_current_page(migration_database, monkeypatch):
    from test_source_discovery import exercise_common_crawl_budget_rollback

    exercise_common_crawl_budget_rollback(
        SourceDiscoveryStore(PostgresRepository(migration_database)), monkeypatch,
    )
