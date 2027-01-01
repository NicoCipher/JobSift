from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.domain.models import CollectionStatus, Job, SourceTarget
from job_scout.incremental_collection import (
    IncrementalTargetState,
    snapshot_incremental_target_state,
)
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.storage.sqlite import SQLiteRepository


def target() -> SourceTarget:
    return SourceTarget(board_id="acme", company="Acme Inc", employer_id="acme")


def greenhouse_job(job_id: int, *, first_published: str | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": job_id,
        "title": f"Software Engineer {job_id}",
        "location": {"name": "Remote"},
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        "content": "<p>Build reliable software.</p>",
        "updated_at": "2026-10-04T09:00:00Z",
        "departments": [{"name": "Engineering"}],
        "offices": [],
    }
    if first_published is not None:
        payload["first_published"] = first_published
    return payload


def smartrecruiters_posting(
    job_id: str,
    *,
    released_date: str | None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": job_id,
        "uuid": f"12345678-1234-4234-8234-{int(job_id):012d}",
        "name": f"Software Engineer {job_id}",
        "company": {"identifier": "acme", "name": "Acme Inc"},
        "location": {
            "city": "Remote",
            "country": "us",
            "remote": True,
        },
        "ref": f"https://api.smartrecruiters.com/v1/companies/acme/postings/{job_id}",
    }
    if released_date is not None:
        payload["releasedDate"] = released_date
    return payload



@pytest.mark.parametrize("wrong_url", [
    "https://boards.greenhouse.io/acme/jobs/102",
    "https://boards.eu.greenhouse.io/other/jobs/101",
    "https://job-boards.greenhouse.io/acme/jobs/101?gh_jid=102",
    "https://boards.greenhouse.io/embed/job_app?for=other&token=101",
    "https://boards.greenhouse.io/embed/job_app?for=acme&token=102",
    "https://job-boards.greenhouse.io/acme",
    "https://careers.example/jobs?gh_jid=102",
    "https://careers.example/jobs",

])
def test_native_greenhouse_bulk_rejects_contradictory_hosted_url_without_losing_valid_sibling(wrong_url):
    jobs = [greenhouse_job(101, first_published=datetime.now(UTC).isoformat()) | {"absolute_url": wrong_url},
            greenhouse_job(202, first_published=datetime.now(UTC).isoformat())]
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": jobs, "meta": {"total": 2}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = GreenhouseCollector(client).collect(target())
    assert result.status == CollectionStatus.PARTIAL
    assert [job.source_job_id for job in result.jobs] == ["202"]
    assert len(calls) == 1
    assert "Greenhouse hosted URL posting mismatch" in result.errors[0]


@pytest.mark.parametrize("stale", [True, False])
def test_native_greenhouse_rejects_conflicts_before_incremental_bulk_suppression(stale):
    stamp = datetime.now(UTC) - timedelta(days=5) if stale else None
    row = greenhouse_job(101, first_published=stamp.isoformat() if stamp else None)
    row["absolute_url"] = "https://boards.greenhouse.io/wrong/jobs/101"
    state = IncrementalTargetState(source="greenhouse", board_id="acme", known_source_job_ids=["101"])
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())
    assert result.status == CollectionStatus.PARTIAL
    assert not result.jobs and len(calls) == 1
    assert not collector.last_retained_revisions
    assert collector.last_counts["suppressed_known_unknown_age"] == 0
    assert collector.last_counts["suppressed_known_stale"] == 0


@pytest.mark.parametrize("stale", [True, False])
@pytest.mark.parametrize("wrong_url", [
    "https://boards.greenhouse.io/acme/jobs/102",
    "https://boards.greenhouse.io/embed/job_app?for=acme&token=102",
    "https://job-boards.greenhouse.io/acme",
    "https://careers.example/jobs?gh_jid=102",
])
def test_native_greenhouse_warm_index_checks_contradiction_before_retaining_revision(stale, wrong_url):
    stamp = datetime.now(UTC) - timedelta(days=5 if stale else 0)
    row = greenhouse_job(101, first_published=stamp.isoformat())
    row["absolute_url"] = wrong_url
    revision = GreenhouseCollector._revision(_GreenhouseJob.model_validate(row))
    assert revision
    state = IncrementalTargetState(
        source="greenhouse", board_id="acme", known_source_job_ids=["101"],
        active_posted_at_by_source_job_id={"101": stamp}, provider_revisions={"101": revision},
    )
    calls = []

    def handler(request):
        calls.append(request.url.params.get("content"))
        return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())
    assert result.status == CollectionStatus.PARSE_FAILURE
    assert not result.jobs and calls == ["false"]
    assert not collector.last_retained_revisions


def test_native_greenhouse_detail_conflict_retains_valid_unknown_age_index_placeholder():
    row = greenhouse_job(101)
    detail = row | {"absolute_url": "https://boards.greenhouse.io/acme/jobs/102",
                    "first_published": datetime.now(UTC).isoformat()}
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/101"):
            return httpx.Response(200, json=detail)
        return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}})

    state = IncrementalTargetState(source="greenhouse", board_id="acme")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = GreenhouseCollector(client, incremental_states=[state]).collect(target())
    assert result.status == CollectionStatus.PARTIAL
    assert len(result.jobs) == 1 and result.jobs[0].posted_at is None
    assert str(result.jobs[0].canonical_url) == row["absolute_url"]
    assert calls == ["/v1/boards/acme/jobs", "/v1/boards/acme/jobs/101"]


def test_greenhouse_incremental_hydrates_new_unknown_age_posting_once() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/v1/boards/acme/jobs":
            return httpx.Response(
                200,
                json={"jobs": [greenhouse_job(1)]},
                request=request,
            )
        assert request.url.path == "/v1/boards/acme/jobs/1"
        return httpx.Response(
            200,
            json={
                **greenhouse_job(1),
                "first_published": "2026-10-04T09:30:00Z",
            },
            request=request,
        )

    state = IncrementalTargetState(source="greenhouse", board_id="acme")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())

    assert result.status is CollectionStatus.SUCCESS
    assert len(result.jobs) == 1
    assert result.jobs[0].posted_at == datetime(2026, 10, 4, 9, 30, tzinfo=UTC)
    assert collector.last_counts["detail_requests"] == 1
    assert collector.last_counts["incremental_new_ids"] == 1
    assert requests == ["/v1/boards/acme/jobs", "/v1/boards/acme/jobs/1"]


def test_greenhouse_incremental_reuses_active_freshness_without_detail_read() -> None:
    posted_at = datetime.now(UTC)
    state = IncrementalTargetState(
        source="greenhouse",
        board_id="acme",
        known_source_job_ids=["1"],
        active_posted_at_by_source_job_id={"1": posted_at},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/boards/acme/jobs"
        return httpx.Response(
            200,
            json={"jobs": [greenhouse_job(1)]},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())

    assert result.status is CollectionStatus.SUCCESS
    assert len(result.jobs) == 1
    assert result.jobs[0].posted_at == posted_at
    assert collector.last_counts["detail_requests"] == 0
    assert collector.last_counts["reused_posted_at"] == 1


def test_greenhouse_incremental_does_not_rehydrate_known_unknown_age_posting() -> None:
    state = IncrementalTargetState(
        source="greenhouse",
        board_id="acme",
        known_source_job_ids=["1"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/boards/acme/jobs"
        return httpx.Response(
            200,
            json={"jobs": [greenhouse_job(1)]},
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())

    assert result.status is CollectionStatus.SUCCESS
    assert result.jobs == []
    assert collector.last_counts["detail_requests"] == 0
    assert collector.last_counts["suppressed_known_unknown_age"] == 1


def test_greenhouse_vanished_rows_do_not_exhaust_detail_budget() -> None:
    vanished = [greenhouse_job(job_id) for job_id in range(1, 201)]
    fresh = greenhouse_job(201)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/boards/acme/jobs":
            return httpx.Response(
                200,
                json={"jobs": [*vanished, fresh]},
                request=request,
            )
        job_id = int(request.url.path.rsplit("/", 1)[-1])
        if job_id <= 200:
            return httpx.Response(404, request=request)
        assert job_id == 201
        return httpx.Response(
            200,
            json={
                **greenhouse_job(201),
                "first_published": datetime.now(UTC).isoformat(),
            },
            request=request,
        )

    state = IncrementalTargetState(source="greenhouse", board_id="acme")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(
            client,
            incremental_states=[state],
            incremental_detail_limit=200,
        )
        result = collector.collect(target())

    assert result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in result.jobs] == ["201"]
    assert collector.last_counts["vanished"] == 200
    assert collector.last_counts["detail_requests"] == 201
    assert collector.last_counts["detail_budget_used"] == 1
    assert collector.last_counts["detail_deferred"] == 0


def test_greenhouse_quarantined_details_make_bounded_progress() -> None:
    indexed = [greenhouse_job(job_id) for job_id in range(1, 202)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/boards/acme/jobs":
            return httpx.Response(
                200,
                json={"jobs": indexed},
                request=request,
            )
        job_id = int(request.url.path.rsplit("/", 1)[-1])
        if job_id <= 200:
            return httpx.Response(
                200,
                json={"id": job_id, "title": None},
                request=request,
            )
        assert job_id == 201
        return httpx.Response(
            200,
            json={
                **greenhouse_job(201),
                "first_published": datetime.now(UTC).isoformat(),
            },
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = GreenhouseCollector(
            client,
            incremental_states=[
                IncrementalTargetState(source="greenhouse", board_id="acme")
            ],
            incremental_detail_limit=200,
        )
        first_result = first.collect(target())

        assert first_result.status is CollectionStatus.PARTIAL
        assert len(first_result.jobs) == 200
        assert all(job.posted_at is None for job in first_result.jobs)
        assert first.last_counts["quarantined"] == 200
        assert first.last_counts["detail_deferred"] == 1

        retry_state = IncrementalTargetState(
            source="greenhouse",
            board_id="acme",
            known_source_job_ids=sorted(
                job.source_job_id for job in first_result.jobs
            ),
        )
        second = GreenhouseCollector(
            client,
            incremental_states=[retry_state],
            incremental_detail_limit=200,
        )
        second_result = second.collect(target())

    assert second_result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in second_result.jobs] == ["201"]
    assert second.last_counts["suppressed_known_unknown_age"] == 200
    assert second.last_counts["detail_requests"] == 1
    assert second.last_counts["detail_deferred"] == 0


def test_greenhouse_terminal_detail_4xx_makes_bounded_progress() -> None:
    indexed = [greenhouse_job(job_id) for job_id in range(1, 202)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/boards/acme/jobs":
            return httpx.Response(
                200,
                json={"jobs": indexed},
                request=request,
            )
        job_id = int(request.url.path.rsplit("/", 1)[-1])
        if job_id <= 200:
            return httpx.Response(422, request=request)
        assert job_id == 201
        return httpx.Response(
            200,
            json={
                **greenhouse_job(201),
                "first_published": datetime.now(UTC).isoformat(),
            },
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = GreenhouseCollector(
            client,
            incremental_states=[
                IncrementalTargetState(source="greenhouse", board_id="acme")
            ],
            incremental_detail_limit=200,
        )
        first_result = first.collect(target())

        assert first_result.status is CollectionStatus.PARTIAL
        assert len(first_result.jobs) == 200
        assert all(job.posted_at is None for job in first_result.jobs)
        assert first.last_counts["quarantined"] == 200
        assert first.last_counts["detail_deferred"] == 1

        retry_state = IncrementalTargetState(
            source="greenhouse",
            board_id="acme",
            known_source_job_ids=sorted(
                job.source_job_id for job in first_result.jobs
            ),
        )
        second = GreenhouseCollector(
            client,
            incremental_states=[retry_state],
            incremental_detail_limit=200,
        )
        second_result = second.collect(target())

    assert second_result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in second_result.jobs] == ["201"]
    assert second.last_counts["suppressed_known_unknown_age"] == 200
    assert second.last_counts["detail_requests"] == 1
    assert second.last_counts["detail_deferred"] == 0


def test_smartrecruiters_incremental_skips_stale_detail_hydration() -> None:
    state = IncrementalTargetState(source="smartrecruiters", board_id="acme")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/companies/acme/postings"
        return httpx.Response(
            200,
            json={
                "limit": 100,
                "offset": 0,
                "totalFound": 1,
                "content": [
                    smartrecruiters_posting(
                        "1",
                        released_date="2020-01-01T00:00:00Z",
                    )
                ],
            },
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = SmartRecruitersCollector(client, incremental_states=[state])
        result = collector.collect(target())

    assert result.status is CollectionStatus.SUCCESS
    assert result.jobs == []
    assert collector.last_counts["detail_requests"] == 0
    assert collector.last_counts["incremental_stale_suppressed"] == 1


def test_incremental_state_rejects_active_timestamp_for_unknown_identity() -> None:
    with pytest.raises(ValueError, match="known provider id"):
        IncrementalTargetState(
            source="greenhouse",
            board_id="acme",
            active_posted_at_by_source_job_id={"1": datetime.now(UTC)},
        )


def test_snapshot_includes_live_job_identity_and_posted_at_without_retention_evidence(
    tmp_path,
) -> None:
    repository = SQLiteRepository(tmp_path / "inventory.db")
    posted_at = datetime.now(UTC)
    repository.upsert_job(
        Job(
            id="job-1",
            source="greenhouse",
            source_job_id="1",
            source_board_id="acme",
            title="Software Engineer",
            company="Acme Inc",
            job_url="https://boards.greenhouse.io/acme/jobs/1",
            canonical_url="https://boards.greenhouse.io/acme/jobs/1",
            posted_at=posted_at,
            content_fingerprint="fingerprint-1",
        )
    )
    with repository.connect() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM job_retention_evidence WHERE job_id=?",
                ("job-1",),
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM job_identity_ledger "
                "WHERE source=? AND source_board_id=? AND source_job_id=?",
                ("greenhouse", "acme", "1"),
            ).fetchone()
            is None
        )

    registry = ProductionSourceRegistry(
        registry_id="incremental-test",
        target_universe_git_blob_sha="0" * 40,
        health_manifest_sha256="1" * 64,
        health_evidence_updated_at="2026-10-04T00:00:00Z",
        target_counts_by_source={"greenhouse": 1},
        targets=[
            ProductionTarget(
                target_identity="greenhouse:acme",
                source="greenhouse",
                coordinates={"board": "acme"},
                company_hint="Acme Inc",
            )
        ],
    )

    states = snapshot_incremental_target_state(repository, registry)

    assert len(states) == 1
    assert states[0].known_source_job_ids == ["1"]
    assert states[0].active_posted_at_by_source_job_id == {"1": posted_at}


def test_snapshot_scopes_pruned_identity_memory_to_approved_boards(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "inventory.db")
    now = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)

    def pruned_job(identifier: str, board_id: str) -> Job:
        return Job(
            id=f"{board_id}-{identifier}",
            source="greenhouse",
            source_job_id=identifier,
            source_board_id=board_id,
            title="Software Engineer",
            company="Acme Inc",
            job_url=f"https://boards.greenhouse.io/{board_id}/jobs/{identifier}",
            canonical_url=f"https://boards.greenhouse.io/{board_id}/jobs/{identifier}",
            content_fingerprint=f"fingerprint-{board_id}-{identifier}",
        )

    repository.record_pruned_identities(
        [
            pruned_job("retained-1", "acme"),
            pruned_job("retired-1", "retired-board"),
        ],
        pruned_at=now,
    )
    registry = ProductionSourceRegistry(
        registry_id="incremental-approved-board-test",
        target_universe_git_blob_sha="0" * 40,
        health_manifest_sha256="1" * 64,
        health_evidence_updated_at="2026-10-07T00:00:00Z",
        target_counts_by_source={"greenhouse": 1},
        targets=[
            ProductionTarget(
                target_identity="greenhouse:acme",
                source="greenhouse",
                coordinates={"board": "acme"},
                company_hint="Acme Inc",
            )
        ],
    )

    states = snapshot_incremental_target_state(repository, registry)

    assert len(states) == 1
    assert states[0].known_source_job_ids == ["retained-1"]



def test_postgres_incremental_snapshot_reads_posted_at_scalar_only():
    posted_at = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    queries = []

    class Cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class Connection:
        is_postgres = True

        def execute(self, statement, parameters=()):
            queries.append((statement, tuple(parameters)))
            if "FROM jobs" in statement:
                return Cursor(
                    [
                        {
                            "source": "greenhouse",
                            "source_board_id": "acme",
                            "source_job_id": "1",
                            "posted_at": posted_at.isoformat(),
                        }
                    ]
                )
            return Cursor(
                [
                    {
                        "source": "greenhouse",
                        "source_board_id": "acme",
                        "source_job_id": "pruned-2",
                    }
                ]
            )

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Repository:
        def connect(self):
            return Connection()

    registry = ProductionSourceRegistry(
        registry_id="incremental-postgres-test",
        target_universe_git_blob_sha="0" * 40,
        health_manifest_sha256="1" * 64,
        health_evidence_updated_at="2026-10-07T00:00:00Z",
        target_counts_by_source={"greenhouse": 1},
        targets=[
            ProductionTarget(
                target_identity="greenhouse:acme",
                source="greenhouse",
                coordinates={"board": "acme"},
                company_hint="Acme Inc",
            )
        ],
    )

    states = snapshot_incremental_target_state(Repository(), registry)

    assert states[0].known_source_job_ids == ["1", "pruned-2"]
    assert states[0].active_posted_at_by_source_job_id == {"1": posted_at}
    jobs_query, jobs_parameters = next(
        query for query in queries if "FROM jobs" in query[0]
    )
    ledger_query, ledger_parameters = next(
        query for query in queries if "FROM job_identity_ledger" in query[0]
    )
    assert "payload_json::jsonb->>'posted_at'" in jobs_query
    assert "source_job_id,payload_json FROM jobs" not in jobs_query
    assert "WHERE (source,source_board_id) IN ((?,?))" in jobs_query
    assert "WHERE (source,source_board_id) IN ((?,?))" in ledger_query
    assert jobs_parameters == ("greenhouse", "acme")
    assert ledger_parameters == ("greenhouse", "acme")


def test_warm_checkpoint_replaces_planner_database_reads(tmp_path):
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    repository = SQLiteRepository(tmp_path / "checkpoint.db")
    now = datetime(2026, 12, 23, 8, tzinfo=UTC)
    registry = ProductionSourceRegistry(
        registry_id="checkpoint-test", target_universe_git_blob_sha="0" * 40,
        health_manifest_sha256="1" * 64, health_evidence_updated_at=now.isoformat(),
        target_counts_by_source={"greenhouse": 1}, targets=[ProductionTarget(
            target_identity="greenhouse:acme", source="greenhouse", coordinates={"board": "acme"},
            company_hint="Acme Inc",
        )],
    )
    repository.upsert_job(Job(
        id="warm", source="greenhouse", source_job_id="1", source_board_id="acme",
        title="Software Engineer", company="Acme Inc", posted_at=now,
        job_url="https://boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1", content_fingerprint="known",
    ))
    cold = IncrementalCheckpointStore()
    metrics = {}
    seed = snapshot_incremental_target_state(repository, registry, checkpoint=cold,
                                            observed_at=now, metrics=metrics)
    assert metrics == {"checkpoint_targets": 0, "database_targets": 1}
    path = tmp_path / "warm.json"
    cold.save_atomic(path)
    loaded = IncrementalCheckpointStore.load(path)

    class NoDatabase:
        def connect(self):
            raise AssertionError("warm planner must not connect to the database")

    warm = snapshot_incremental_target_state(NoDatabase(), registry, checkpoint=loaded,
                                            observed_at=now + timedelta(hours=1), metrics=metrics)
    assert warm == seed
    assert metrics == {"checkpoint_targets": 1, "database_targets": 0}
    # Expired state must explicitly use the small approved-board bootstrap path.
    again = snapshot_incremental_target_state(repository, registry, checkpoint=loaded,
                                             observed_at=now + timedelta(hours=49), metrics=metrics)
    assert again == seed
    assert metrics == {"checkpoint_targets": 0, "database_targets": 1}

@pytest.mark.parametrize("change", [
    {"source": "smartrecruiters"},
    {"provider_revisions": {}},
    {"lightweight_detail_shape_miss_at": datetime(2026, 1, 1)},
])
def test_detail_shape_backoff_state_is_only_for_timezone_bound_greenhouse_revisions(change):
    valid = {
        "source": "greenhouse", "board_id": "acme", "known_source_job_ids": ["101"],
        "provider_revisions": {"101": "1" * 16},
        "lightweight_detail_shape_miss_at": datetime.now(UTC),
    }
    assert IncrementalTargetState(**valid).lightweight_detail_shape_miss_at is not None
    with pytest.raises(ValueError, match="invalid lightweight detail shape evidence"):
        IncrementalTargetState(**{**valid, **change})


@pytest.mark.parametrize("invalid", ["2026-12-23", "2026-12-23T12:00:00", 1798027200, "1798027200"])
@pytest.mark.parametrize("warm", [False, True])
def test_greenhouse_offsetless_publication_remains_unknown(invalid, warm):
    row = greenhouse_job(1, first_published=invalid)
    row["metadata"] = []
    calls = []

    def handler(request):
        calls.append(request.url.path)
        value = row if request.url.path.endswith("/1") else {"jobs": [row], "meta": {"total": 1}}
        return httpx.Response(200, json=value)

    state = IncrementalTargetState(
        source="greenhouse", board_id="acme", known_source_job_ids=["1"],
        active_posted_at_by_source_job_id={"1": datetime.now(UTC)},
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = GreenhouseCollector(client, incremental_states=[state] if warm else None)
        result = collector.collect(target())
    assert result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in result.jobs] == ["1"]
    assert result.jobs[0].posted_at is None


@pytest.mark.parametrize(
    ("kind", "proof"),
    [
        ("unchanged", True), ("known_stale", True), ("string_id", False),
        ("duplicate", False), ("missing_total", False), ("partial_range", False),
        ("redirect", False), ("wrong_url", False), ("changed", False),
        ("empty", False), ("206", False), ("429", False),
    ],
)
def test_greenhouse_health_proof_only_from_fresh_exact_light_index(kind, proof):
    stamp = datetime.now(UTC) - timedelta(days=5 if kind == "known_stale" else 0)
    row = greenhouse_job(101, first_published=stamp.isoformat())
    revision = GreenhouseCollector._revision(_GreenhouseJob.model_validate(row))
    assert revision
    state = IncrementalTargetState(
        source="greenhouse", board_id="acme", known_source_job_ids=["101"],
        active_posted_at_by_source_job_id={"101": stamp}, provider_revisions={"101": revision},
    )
    calls = []

    def handler(request):
        calls.append(request.url.params.get("content"))
        if request.url.params.get("content") == "false":
            payload = {"jobs": [dict(row)], "meta": {"total": 1}}
            if kind == "string_id":
                payload["jobs"][0]["id"] = "101"
            elif kind == "duplicate":
                payload = {"jobs": [dict(row), dict(row)], "meta": {"total": 2}}
            elif kind == "missing_total":
                payload.pop("meta")
            elif kind == "empty":
                payload = {"jobs": [], "meta": {"total": 0}}
            elif kind == "changed":
                payload["jobs"][0]["updated_at"] = (stamp + timedelta(minutes=1)).isoformat()
            if kind == "wrong_url":
                payload["jobs"][0]["absolute_url"] = "https://boards.greenhouse.io/another/jobs/101"
            if kind == "redirect" and request.url.host == "boards-api.greenhouse.io":
                return httpx.Response(302, headers={"location": str(request.url).replace(
                    "boards-api.greenhouse.io", "example.test"
                )})
            return httpx.Response(
                int(kind) if kind in {"206", "429"} else 200, json=payload,
                headers={"Content-Range": "items 0-0/1"} if kind == "partial_range" else {},
            )
        if request.url.params.get("content") == "true":
            return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}})
        return httpx.Response(200, json=row | {"updated_at": (stamp + timedelta(minutes=1)).isoformat()})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        collector = GreenhouseCollector(client, incremental_states=[state])
        result = collector.collect(target())
    assert (collector.last_counts.get("greenhouse_health_light_full_200") == 1) == proof
    if proof:
        assert calls == ["false"] and result.status == CollectionStatus.SUCCESS and not result.jobs
        assert result.raw_postings_received == 1
        assert collector.last_counts["suppressed_known_stale"] + len(collector.last_retained_revisions) == 1
