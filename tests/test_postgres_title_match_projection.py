"""Disposable PostgreSQL proof of matching-only description hydration."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout.domain.models import Job, RemoteStatus, SearchBrief, WorkModeRule
from job_scout.matching.matcher import match_job
from job_scout.sourcing_plan import (
    _POSTGRES_MATCH_INVENTORY_SQL,
    _POSTGRES_TITLE_MATCH_INVENTORY_SQL,
    evaluate_recent_inventory,
    load_recent_inventory_snapshot,
)
from job_scout.storage.postgres import PostgresRepository

__all__ = ["migration_database"]
pytestmark = pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable local CI service only",
)
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
BRIEF = SearchBrief(
    client_id="title-projection-client",
    target_roles=["Software Engineer", "Full Stack Developer"],
    work_mode=WorkModeRule(modes=[RemoteStatus.REMOTE], intent="must", unknown_policy="review"),
    must_have_terms=["Python"],
)


def job(identity, title, **overrides):
    return Job.model_validate({
        "id": identity, "source": "greenhouse", "source_job_id": identity,
        "source_board_id": "projection-board", "title": title,
        "company": "Synthetic QA", "description_text": "Python services. " * 200,
        "description_html": "<p>provider HTML</p>", "raw_metadata": {"other": "unused"},
        "job_url": f"https://example.invalid/{identity}",
        "canonical_url": f"https://example.invalid/{identity}",
        "posted_at": NOW - timedelta(hours=1), "discovered_at": NOW, "last_seen_at": NOW,
        "remote_status": RemoteStatus.REMOTE, "content_fingerprint": f"projection-{identity}",
        **overrides,
    })


class CapturedRepository:
    """Read-only capture of actual SQL value sizes, with an optional isolated concurrent edit."""

    def __init__(self, repo, before_hydration=None):
        self.repo = repo
        self.before_hydration = before_hydration
        self.bytes = 0
        self.hydrated = []
        self.read_only_snapshot = False

    @contextmanager
    def connect(self):
        with self.repo.connect() as real:
            outer = self

            class Shadow:
                is_postgres = True

                def execute(self, statement, args=()):
                    if statement.startswith("SELECT id,payload_json::jsonb"):
                        outer.hydrated = list(args[0])
                        if outer.before_hydration:
                            outer.before_hydration()
                    cursor = real.execute(statement, args)
                    if statement.startswith("SET TRANSACTION"):
                        outer.read_only_snapshot = (
                            real.execute("SHOW transaction_isolation").fetchone()[0] == "repeatable read"
                            and real.execute("SHOW transaction_read_only").fetchone()[0] == "on"
                        )
                        return cursor
                    if statement in (_POSTGRES_TITLE_MATCH_INVENTORY_SQL, _POSTGRES_MATCH_INVENTORY_SQL):
                        rows = cursor.fetchall()
                        outer.bytes += sum(len(row["payload_json"].encode())
                                          + len((row["fallback_first_seen_at"] or "").encode())
                                          + (len(row["storage_id"].encode()) + 1 if statement == _POSTGRES_TITLE_MATCH_INVENTORY_SQL else 0)
                                          for row in rows)
                        return iter(rows)
                    if statement.startswith("SELECT id,payload_json::jsonb"):
                        rows = cursor.fetchall()
                        outer.bytes += sum(len(row["id"].encode()) + len(row["description_text"].encode())
                                          for row in rows)
                        from types import SimpleNamespace
                        return SimpleNamespace(fetchall=lambda: rows)
                    return cursor

            yield Shadow()


def test_title_projection_actual_sql_values_matching_and_snapshot(migration_database):
    repo = PostgresRepository(migration_database)
    rows = [
        job("eligible", "Software Engineer"),
        job("full-stack", "FULL-STACK Developer"),
        job("missing-skill", "Software Engineer", description_text="No required skill."),
        job("unknown-date", "Software Engineer", posted_at=None),
        job("no-description", "Software Engineer", description_text=None),
        job("compact", "Software Engineer", source="lever",
            raw_metadata={"scoped_compact_core_v1": {"fixture": True}}),
        job("old", "Software Engineer", posted_at=NOW - timedelta(hours=73)),
        job("closed", "Software Engineer"),
        *[job(f"rejected-{i:02d}", "Account Manager") for i in range(50)],
    ]
    repo.upsert_jobs(rows)
    with repo.connect() as c:
        c.execute("UPDATE jobs SET lifecycle='closed' WHERE id='closed'")
    full_read = CapturedRepository(repo)
    baseline = load_recent_inventory_snapshot(repository=full_read, evaluated_at=NOW)
    compact_read = CapturedRepository(repo)
    compact = load_recent_inventory_snapshot(repository=compact_read, evaluated_at=NOW, matching_brief=BRIEF)
    assert compact_read.read_only_snapshot
    assert compact.description_projection_roles == tuple(BRIEF.target_roles)
    assert baseline.description_projection_roles is None
    with pytest.raises(ValueError, match="snapshot role list"):
        evaluate_recent_inventory(repository=repo, brief=BRIEF.model_copy(update={"target_roles": ["Account Manager"]}),
                                  evaluated_at=NOW, snapshot=compact)
    assert [j.id for j in baseline.jobs] == [j.id for j in compact.jobs]
    assert not {"old", "closed"} & {j.id for j in compact.jobs}
    assert set(compact_read.hydrated) == {"eligible", "full-stack", "missing-skill", "unknown-date", "compact"}
    assert compact_read.bytes < full_read.bytes / 2
    print(f"Actual SQL result value bytes: current={full_read.bytes} title+hydrate={compact_read.bytes}")
    for original, reduced in zip(baseline.jobs, compact.jobs, strict=True):
        a = match_job(original, BRIEF).model_copy(update={"evaluated_at": NOW})
        b = match_job(reduced, BRIEF).model_copy(update={"evaluated_at": NOW})
        assert a == b
    full_report = evaluate_recent_inventory(repository=repo, brief=BRIEF, evaluated_at=NOW, snapshot=baseline)
    lean_report = evaluate_recent_inventory(repository=repo, brief=BRIEF, evaluated_at=NOW, snapshot=compact)
    assert lean_report == full_report

    # The second read must still see the original description when an
    # independent disposable transaction updates the row after phase one.
    before = next(j for j in baseline.jobs if j.id == "eligible")

    def update_concurrently():
        with repo.connect() as c:
            row = c.execute("SELECT payload_json FROM jobs WHERE id='eligible'").fetchone()
            changed = json.loads(row["payload_json"])
            changed["description_text"] = "New version lacks required skill."
            c.execute("UPDATE jobs SET payload_json=? WHERE id='eligible'", (json.dumps(changed),))

    observed = load_recent_inventory_snapshot(repository=CapturedRepository(repo, update_concurrently),
                                              evaluated_at=NOW, matching_brief=BRIEF)
    assert next(j for j in observed.jobs if j.id == "eligible").description_text == before.description_text
    after = load_recent_inventory_snapshot(repository=repo, evaluated_at=NOW)
    assert next(j for j in after.jobs if j.id == "eligible").description_text == "New version lacks required skill."


@pytest.mark.parametrize("bad", [5, [], {"not": "text"}, True])
def test_title_projection_does_not_hide_invalid_descriptions(migration_database, bad):
    repo = PostgresRepository(migration_database)
    repo.upsert_jobs([job("bad", "Account Manager")])
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs WHERE id='bad'").fetchone()
        payload = json.loads(row["payload_json"])
        payload["description_text"] = bad
        c.execute("UPDATE jobs SET payload_json=? WHERE id='bad'", (json.dumps(payload),))
    with pytest.raises(ValidationError, match="description_text"):
        load_recent_inventory_snapshot(repository=repo, evaluated_at=NOW)
    with pytest.raises(ValidationError, match="description_text"):
        load_recent_inventory_snapshot(repository=repo, evaluated_at=NOW, matching_brief=BRIEF)
