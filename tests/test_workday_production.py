from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from job_scout import workday_index, workday_production
from job_scout.domain.models import CollectionResult, CollectionStatus, SearchBrief
from job_scout.production_registry import load_production_registry
from job_scout.workday_index import ITW_BOARD_ID, WorkdayIndexPosting, WorkdayIndexTargetResult

REGISTRY = Path("config/source_registries/production_active_v1.json")
NOW = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)


def _target():
    registry = load_production_registry(REGISTRY)
    production_target = next(target for target in registry.targets if target.source == "workday")
    return registry, production_target


class FakeScanner:
    def __init__(self, result: WorkdayIndexTargetResult) -> None:
        self.result = result
        self.closed = False

    def scan(self, _target):
        return self.result

    def close(self) -> None:
        self.closed = True


class FakeHydrator:
    def __init__(self, *, full_raw: int = 0) -> None:
        self.paths: list[str] | None = None
        self.full_raw = full_raw
        self.full_called = False
        self.last_counts = {}

    def hydrate_paths(self, target, paths):
        self.paths = list(paths)
        self.last_counts = {
            "coverage_mode": "path_hydration",
            "detail_attempts": len(paths),
            "normalized": 0,
        }
        return CollectionResult(
            source="workday",
            target=target,
            status=CollectionStatus.SUCCESS,
            raw_postings_received=len(paths),
        )

    def collect(self, target):
        self.full_called = True
        self.last_counts = {
            "coverage_mode": "broad",
            "detail_attempts": self.full_raw,
            "normalized": 0,
        }
        return CollectionResult(
            source="workday",
            target=target,
            status=CollectionStatus.SUCCESS,
            raw_postings_received=self.full_raw,
        )


def _index_result(target_identity: str, postings, *, status=CollectionStatus.SUCCESS, errors=None):
    return WorkdayIndexTargetResult(
        target_identity=target_identity,
        status=status,
        started_at=NOW,
        completed_at=NOW,
        runtime_ms=10,
        broad_total=len(postings),
        provider_rows_seen=len(postings),
        coverage_mode="broad" if status is CollectionStatus.SUCCESS else "capped_partial",
        postings=list(postings),
        errors=list(errors or []),
    )


def test_monster_board_hydrates_only_bounded_candidate_union():
    registry, production_target = _target()
    postings = [
        WorkdayIndexPosting(
            external_path=f"/job/example/Sales-Associate_R{i}",
            title="Sales Associate",
            posted_on="Posted Today",
        )
        for i in range(12_524)
    ]
    candidate_indexes = (7, 4_321, 12_000)
    for index in candidate_indexes:
        postings[index] = WorkdayIndexPosting(
            external_path=f"/job/example/Software-Engineer_R{index}",
            title="Software Engineer",
            posted_on="Posted Today",
        )

    scanner_result = _index_result(production_target.target_identity, postings)
    hydrator = FakeHydrator()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=6,
        scanner_factory=lambda: FakeScanner(scanner_result),
        hydration_factory=lambda _concurrency: hydrator,
    )

    result = collector.collect(production_target.source_target())

    assert result.status is CollectionStatus.SUCCESS
    assert result.raw_postings_received == 12_524
    assert hydrator.paths == [
        f"/job/example/Software-Engineer_R{index}" for index in candidate_indexes
    ]
    assert collector.last_counts["candidate_paths"] == 3
    assert collector.last_counts["index_title_skipped"] == 12_521
    assert collector.last_counts["detail_attempts"] == 3
    assert collector.last_counts["fallback_full_collection"] is False


def test_unknown_index_evidence_is_hydrated_not_silently_rejected():
    registry, production_target = _target()
    postings = [
        WorkdayIndexPosting(
            external_path="/job/example/Software-Engineer_M1",
            title="Software Engineer",
            posted_on=None,
        ),
        WorkdayIndexPosting(
            external_path="/job/example/Unknown_M2",
            title=None,
            posted_on="Posted Today",
        ),
        WorkdayIndexPosting(
            external_path="/job/example/Software-Engineer_M3",
            title="Software Engineer",
            posted_on="Posted 4 Days Ago",
        ),
        WorkdayIndexPosting(
            external_path="/job/example/Sales-Associate_M4",
            title="Sales Associate",
            posted_on="Posted Today",
        ),
    ]
    hydrator = FakeHydrator()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(
            _index_result(production_target.target_identity, postings)
        ),
        hydration_factory=lambda _concurrency: hydrator,
    )

    collector.collect(production_target.source_target())

    assert hydrator.paths == [
        "/job/example/Software-Engineer_M1",
        "/job/example/Unknown_M2",
    ]
    assert collector.last_counts["uncertain_title_hydrated"] == 1
    assert collector.last_counts["index_stale_skipped"] == 1
    assert collector.last_counts["index_title_skipped"] == 1


def test_incomplete_index_falls_back_to_legacy_full_collection():
    registry, production_target = _target()
    partial = _index_result(
        production_target.target_identity,
        [
            WorkdayIndexPosting(
                external_path="/job/example/Software-Engineer_V1",
                title="Software Engineer",
                posted_on="Posted Today",
            )
        ],
        status=CollectionStatus.PARTIAL,
        errors=["broad offset 20: HTTP 503"],
    )
    hydrator = FakeHydrator(full_raw=12_524)
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(partial),
        hydration_factory=lambda _concurrency: hydrator,
    )

    result = collector.collect(production_target.source_target())

    assert result.status is CollectionStatus.SUCCESS
    assert result.raw_postings_received == 12_524
    assert hydrator.full_called is True
    assert hydrator.paths is None
    assert collector.last_counts["fallback_full_collection"] is True
    assert collector.last_counts["index_errors"] == 1
    assert collector.last_counts["index_http_429_errors"] == 0
    assert collector.last_counts["index_http_5xx_errors"] == 1
    assert "HTTP 503" not in str(collector.last_counts)


@pytest.mark.parametrize(
    ("candidate", "structural_cap", "falls_back"),
    [(True, True, False), (False, True, False), (True, False, True)],
)
def test_mgb_capped_slice_gives_positive_only_evidence(candidate, structural_cap, falls_back):
    registry = load_production_registry(REGISTRY)
    target = next(
        item
        for item in registry.targets
        if item.source_target().board_id == workday_production.MGB_BOARD_ID
    )
    postings = [
        WorkdayIndexPosting(
            external_path=f"/job/example/Position_R{i}",
            title="Software Engineer" if i == 0 and candidate else "Sales Associate",
            posted_on="Posted Today",
        )
        for i in range(workday_index.CAP_TOTAL)
    ]
    error = (
        workday_index.CAP_PARTITION_CONTRACT_MISSING
        if structural_cap
        else "jobFamilyGroup:abc offset 0: HTTP 503"
    )
    partial = _index_result(
        target.target_identity, postings, status=CollectionStatus.PARTIAL, errors=[error]
    )
    hydrator = FakeHydrator(full_raw=12_524)
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(partial),
        hydration_factory=lambda _concurrency: hydrator,
        enable_mgb_capped_pilot=True,
    )

    result = collector.collect(target.source_target())

    assert hydrator.full_called is falls_back
    assert collector.last_counts["fallback_full_collection"] is falls_back
    if falls_back:
        assert result.status is CollectionStatus.SUCCESS
        assert hydrator.paths is None
    else:
        assert result.status is CollectionStatus.PARTIAL
        assert result.errors == [error]
        assert result.raw_postings_received == workday_index.CAP_TOTAL
        assert hydrator.paths == (["/job/example/Position_R0"] if candidate else None)
        assert collector.last_counts["partial_index_positive_only"] is True


@pytest.mark.parametrize(
    ("valid_partition_metadata", "enable_pilot", "candidate_count"),
    [(False, True, 1), (False, True, 9), (False, False, 9), (True, True, 1)],
)
def test_mgb_real_scanner_reconstructs_bounded_cap_decision(
    monkeypatch, valid_partition_metadata, enable_pilot, candidate_count
):
    registry = load_production_registry(REGISTRY)
    target = next(
        item
        for item in registry.targets
        if item.source_target().board_id == workday_production.MGB_BOARD_ID
    )
    target_url = "https://massgeneralbrigham.wd1.myworkdayjobs.com/mgbexternal"
    paths = [f"/job/Remote/Software-Engineer_R{n}" for n in range(candidate_count)]
    cap = workday_index.CAP_TOTAL
    index_calls = []
    hydration_calls = []
    concurrency_values = []
    monkeypatch.setattr(workday_index.time, "sleep", lambda _seconds: None)

    def schedule_index(request):
        assert request.method == "POST"
        params = json.loads(request.content)
        group = params["appliedFacets"].get("jobFamilyGroup")
        offset = params["offset"]
        index_calls.append((group, offset))
        if group:
            return httpx.Response(200, json={"total": 0, "jobPostings": []})
        facets = (
            [{"facetParameter": "jobFamilyGroup", "values": [
                {"id": "a", "count": 1001}, {"id": "b", "count": 1001},
            ]}]
            if valid_partition_metadata
            else []
        )
        return httpx.Response(200, json={
            "total": cap,
            "facets": facets,
            "jobPostings": [
                {
                    "externalPath": paths[n] if n < candidate_count else f"/job/Other_R{n}",
                    "title": "Software Engineer" if n < candidate_count else "Sales Associate",
                    "postedOn": "Posted Today",
                }
                for n in range(offset, min(offset + params["limit"], cap))
            ],
        })

    def schedule_hydration(request):
        hydration_calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(429, headers={"Retry-After": "60"})
        candidate_path = next(path for path in paths if request.url.path.endswith(path))
        return httpx.Response(200, json={"jobPostingInfo": {
            "jobReqId": candidate_path.rsplit("_", 1)[1],
            "title": "Software Engineer",
            "externalPath": candidate_path,
            "externalUrl": target_url + candidate_path,
            "jobDescription": "<p>Build internal applications.</p>",
            "location": "Remote, United States",
            "remoteType": "Remote",
            "timeType": "Full time",
            "postedOn": "Posted Today",
        }})

    def make_hydrator(concurrency):
        concurrency_values.append(concurrency)
        return workday_production.WorkdayCollector(
            httpx.Client(transport=httpx.MockTransport(schedule_hydration)),
            delay=0,
            detail_concurrency=concurrency,
        )

    pilot_kwargs = {"enable_mgb_capped_pilot": True} if enable_pilot else {}
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="fixture", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: workday_index.WorkdayIndexScanner(
            httpx.Client(transport=httpx.MockTransport(schedule_index)), delay=0
        ),
        hydration_factory=make_hydrator,
        **pilot_kwargs,
    )

    result = collector.collect(target.source_target())

    broad_calls = [(None, offset) for offset in range(0, cap, workday_index.LIMIT)]
    assert collector.last_counts["index_provider_rows_seen"] == cap
    assert collector.last_counts["index_unique_postings"] == cap
    if valid_partition_metadata or not enable_pilot:
        partitions = [(["a"], 0), (["b"], 0)] if valid_partition_metadata else []
        assert index_calls == [*broad_calls, *partitions]
        assert collector.last_counts["index_errors"] == (2 if valid_partition_metadata else 1)
        assert collector.last_counts["fallback_full_collection"] is True
        assert {method for method, _ in hydration_calls} == {"POST"}
        assert concurrency_values == [4]
        assert result.status is CollectionStatus.RATE_LIMITED
    else:
        expected = paths[:workday_production.MGB_PILOT_MAX_DETAILS]
        assert index_calls == broad_calls
        assert collector.last_counts["fallback_full_collection"] is False
        assert collector.last_counts["partial_index_positive_only"] is True
        assert collector.last_counts["partial_index_detail_deferred"] == len(paths) - len(expected)
        assert concurrency_values == [1]
        assert [method for method, _ in hydration_calls] == ["GET"] * len(expected)
        assert len(hydration_calls) == len(expected)
        assert all(
            url.endswith(path) for (_, url), path in zip(hydration_calls, expected, strict=True)
        )
        assert result.status is CollectionStatus.PARTIAL
        assert result.errors == [workday_index.CAP_PARTITION_CONTRACT_MISSING]
        assert [job.source_job_id for job in result.jobs] == [
            path.rsplit("_", 1)[1] for path in expected
        ]


def test_full_fallback_preserves_first_stage_numeric_evidence_without_error_text():
    registry, production_target = _target()
    first_errors = ["broad offset 0: HTTP 503", "broad offset 20: response is not JSON"]
    probe = _index_result(production_target.target_identity, [],
                          status=CollectionStatus.PROVIDER_ERROR, errors=first_errors)

    class ThrottledFallback(FakeHydrator):
        def collect(self, target):
            self.full_called = True
            return CollectionResult(source="workday", target=target,
                                    status=CollectionStatus.RATE_LIMITED,
                                    errors=["broad offset 0: HTTP 429"])

    hydrator = ThrottledFallback()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="fixture", target_roles=["Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(probe),
        hydration_factory=lambda _: hydrator,
    )

    result = collector.collect(production_target.source_target())

    assert result.status is CollectionStatus.RATE_LIMITED
    assert result.errors == ["broad offset 0: HTTP 429"]
    assert hydrator.full_called
    assert collector.last_counts["index_status"] == "provider_error"
    assert collector.last_counts["index_errors"] == 2
    assert collector.last_counts["index_http_429_errors"] == 0
    assert collector.last_counts["index_http_5xx_errors"] == 1
    assert all(error not in str(collector.last_counts) for error in first_errors)


def test_active_profile_bindings_ignore_unbound_example_plans(tmp_path, monkeypatch):
    plan_dir = tmp_path / "config" / "sourcing_plans"
    brief_dir = tmp_path / "config" / "search_briefs"
    plan_dir.mkdir(parents=True)
    brief_dir.mkdir(parents=True)

    active_brief = SearchBrief(client_id="client-a", target_roles=["Software Engineer"])
    example_brief = SearchBrief(client_id="example", target_roles=["Example Role"])
    (brief_dir / "active.json").write_text(active_brief.model_dump_json(), encoding="utf-8")
    (brief_dir / "example.json").write_text(example_brief.model_dump_json(), encoding="utf-8")

    active_plan = {
        "plan_version": "sourcing-plan-v1",
        "plan_id": "active-plan",
        "search_brief": "../search_briefs/active.json",
        "database": "../../runtime/jobs.sqlite3",
        "csv": "../../exports/jobs.csv",
        "targets": [
            {
                "source": "greenhouse",
                "company": "Example",
                "board": "example",
            }
        ],
    }
    example_plan = {
        **active_plan,
        "plan_id": "example-plan",
        "search_brief": "../search_briefs/example.json",
    }
    (plan_dir / "active.json").write_text(json.dumps(active_plan), encoding="utf-8")
    (plan_dir / "example.json").write_text(json.dumps(example_plan), encoding="utf-8")

    class FakeProfileStore:
        def __init__(self, _repository) -> None:
            pass

        def active(self):
            return (
                SimpleNamespace(
                    client_id="client-a",
                    destination_id="jobs",
                    sourcing_plan_id="active-plan",
                ),
            )

    monkeypatch.setattr(workday_production, "ClientDeliveryProfileStore", FakeProfileStore)
    monkeypatch.setattr(
        workday_production,
        "OperatorClientStore",
        lambda _repository: SimpleNamespace(list=lambda: ()),
    )

    bindings = workday_production.resolve_active_workday_brief_bindings(
        repository=object(),
        plan_dir=plan_dir,
        repo_root=tmp_path,
    )

    assert len(bindings) == 1
    assert bindings[0].path == "config/search_briefs/active.json"
    workday_production.verify_active_workday_brief_bindings(
        repository=object(),
        plan_dir=plan_dir,
        repo_root=tmp_path,
        expected=bindings,
    )

    class ChangedProfileStore:
        def __init__(self, _repository) -> None:
            pass

        def active(self):
            return (
                SimpleNamespace(
                    client_id="example",
                    destination_id="jobs",
                    sourcing_plan_id="example-plan",
                ),
            )

    monkeypatch.setattr(
        workday_production,
        "ClientDeliveryProfileStore",
        ChangedProfileStore,
    )
    with pytest.raises(ValueError, match="snapshot changed"):
        workday_production.verify_active_workday_brief_bindings(
            repository=object(),
            plan_dir=plan_dir,
            repo_root=tmp_path,
            expected=bindings,
        )

    loaded = workday_production.load_bound_workday_briefs(
        bindings,
        repo_root=tmp_path,
    )
    assert [brief.client_id for brief in loaded] == ["client-a"]

    (brief_dir / "active.json").write_text(
        SearchBrief(client_id="client-a", target_roles=["Changed Role"]).model_dump_json(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="changed after planning"):
        workday_production.load_bound_workday_briefs(bindings, repo_root=tmp_path)


def test_nonmatching_and_stale_rows_remain_pruned_without_list_identity_guessing():
    registry, production_target = _target()
    postings = [
        WorkdayIndexPosting(
            external_path="/job/example/Sales-Associate_LIST-ALIAS",
            title="Sales Associate",
            posted_on="Posted Today",
        ),
        WorkdayIndexPosting(
            external_path="/job/example/Software-Engineer_OTHER-ALIAS",
            title="Software Engineer",
            posted_on="Posted 4 Days Ago",
        ),
    ]
    hydrator = FakeHydrator()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(
            _index_result(production_target.target_identity, postings)
        ),
        hydration_factory=lambda _concurrency: hydrator,
    )

    result = collector.collect(production_target.source_target())

    assert result.status is CollectionStatus.SUCCESS
    assert hydrator.paths is None
    assert collector.last_counts["index_title_skipped"] == 1
    assert collector.last_counts["index_stale_skipped"] == 1


def test_retained_candidate_snapshot_keeps_only_titles_matching_active_briefs(tmp_path):
    from job_scout.domain.models import Job
    from job_scout.storage.sqlite import SQLiteRepository

    _registry, production_target = _target()
    board_id = production_target.source_target().board_id
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    for source_job_id, title in (
        ("R-match", "Software Engineer"),
        ("R-skip", "Sales Associate"),
    ):
        repository.upsert_job(
            Job(
                id=f"job-{source_job_id}",
                source="workday",
                source_job_id=source_job_id,
                source_board_id=board_id,
                title=title,
                company="Example",
                job_url=f"https://example.test/jobs/{source_job_id}",
                canonical_url=f"https://example.test/jobs/{source_job_id}",
                posted_at=NOW,
                content_fingerprint=f"fingerprint-{source_job_id}",
            )
        )

    bindings = workday_production.resolve_retained_workday_candidate_bindings(
        repository=repository,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
    )

    assert bindings == [
        workday_production.WorkdayRetainedCandidateBinding(
            board_id=board_id,
            source_job_ids=["R-match"],
        )
    ]


def test_active_profile_binding_supports_durable_operator_brief(tmp_path):
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.storage.sqlite import SQLiteRepository

    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    brief = SearchBrief(
        client_id="client-a",
        target_roles=["Platform Engineer"],
    )
    OperatorClientStore(repository).upsert(
        client_id="client-a",
        display_name="Acme",
        destination_id="jobs",
        destination_name="Acme Jobs",
        sourcing_plan_id="operator-client-a",
        brief=brief,
    )
    class FakeProfileStore:
        def __init__(self, _repository) -> None:
            pass

        def active(self):
            return (
                SimpleNamespace(
                    client_id="client-a",
                    destination_id="jobs",
                    sourcing_plan_id="operator-client-a",
                ),
            )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        workday_production,
        "ClientDeliveryProfileStore",
        FakeProfileStore,
    )

    plan_dir = tmp_path / "config" / "sourcing_plans"
    plan_dir.mkdir(parents=True)
    bindings = workday_production.resolve_active_workday_brief_bindings(
        repository=repository,
        plan_dir=plan_dir,
        repo_root=tmp_path,
    )

    assert len(bindings) == 1
    assert bindings[0].path is None
    assert bindings[0].brief_json is not None
    loaded = workday_production.load_bound_workday_briefs(
        bindings,
        repo_root=tmp_path,
    )
    assert loaded == [brief]
    monkeypatch.undo()



def test_retained_workday_postgres_reads_title_scalars_not_full_payload():
    queries = []

    class Cursor:
        def fetchall(self):
            return [
                {
                    "source_board_id": "tenant/site",
                    "source_job_id": "R-match",
                    "payload_source": "workday",
                    "payload_board_id": "tenant/site",
                    "payload_source_job_id": "R-match",
                    "title": "Software Engineer",
                },
                {
                    "source_board_id": "tenant/site",
                    "source_job_id": "R-skip",
                    "payload_source": "workday",
                    "payload_board_id": "tenant/site",
                    "payload_source_job_id": "R-skip",
                    "title": "Sales Associate",
                },
            ]

    class Connection:
        is_postgres = True

        def execute(self, statement, _parameters=()):
            queries.append(statement)
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Repository:
        def connect(self):
            return Connection()

    bindings = workday_production.resolve_retained_workday_candidate_bindings(
        repository=Repository(),
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
    )

    assert bindings == [
        workday_production.WorkdayRetainedCandidateBinding(
            board_id="tenant/site",
            source_job_ids=["R-match"],
        )
    ]
    assert len(queries) == 1
    assert "payload_json::jsonb->>'title'" in queries[0]
    assert "source_board_id,source_job_id,payload_json FROM jobs" not in queries[0]


@pytest.mark.parametrize(
    ("first_status", "second_status", "expected_scans", "expected_status"),
    [
        (CollectionStatus.PARTIAL, CollectionStatus.SUCCESS, 2, CollectionStatus.SUCCESS),
        (CollectionStatus.PARTIAL, CollectionStatus.PARTIAL, 2, CollectionStatus.PARTIAL),
        (CollectionStatus.PARTIAL, CollectionStatus.RATE_LIMITED, 2, CollectionStatus.RATE_LIMITED),
        (CollectionStatus.RATE_LIMITED, CollectionStatus.SUCCESS, 1, CollectionStatus.RATE_LIMITED),
    ],
)
def test_hpe_incomplete_index_restarts_only_once_and_never_full_collects(
    monkeypatch, first_status, second_status, expected_scans, expected_status
):
    registry = load_production_registry(REGISTRY)
    target = next(
        t for t in registry.targets
        if t.source == "workday"
        and t.source_target().board_id == workday_production.HPE_BOARD_ID
    )
    partial_path = WorkdayIndexPosting(
        external_path="/job/Software-Engineer_Unconfirmed",
        title="Software Engineer",
        posted_on="Posted Today",
    )
    verified_path = WorkdayIndexPosting(
        external_path="/job/Software-Engineer_Confirmed",
        title="Software Engineer",
        posted_on="Posted Today",
    )
    remaining = iter([first_status, second_status])
    scans = []
    sleeps = []
    monkeypatch.setattr(workday_production.time, "sleep", sleeps.append)

    class Scanner:
        def scan(self, actual_target):
            assert actual_target == target
            status = next(remaining)
            scans.append(status)
            return _index_result(
                target.target_identity,
                [verified_path if status is CollectionStatus.SUCCESS else partial_path],
                status=status,
                errors=[] if status is CollectionStatus.SUCCESS else ["incomplete listing"],
            )

    hydrator = FakeHydrator()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=Scanner,
        hydration_factory=lambda _: hydrator,
    )
    result = collector.collect(target.source_target())
    assert result.status is expected_status
    assert len(scans) == expected_scans == collector.last_counts["index_scans"]
    assert sleeps == ([2.0] if expected_scans == 2 else [])
    assert not hydrator.full_called
    if expected_status is CollectionStatus.SUCCESS:
        assert hydrator.paths == [verified_path.external_path]
    else:
        assert hydrator.paths is None
        assert result.jobs == []
        assert collector.last_counts["index_deferred"] is True



@pytest.mark.parametrize("recent_candidates", [0, 6])
def test_hpe_complete_large_index_cools_only_before_needed_details(monkeypatch, recent_candidates):
    registry = load_production_registry(REGISTRY)
    target = next(
        t for t in registry.targets
        if t.source == "workday"
        and t.source_target().board_id == workday_production.HPE_BOARD_ID
    )
    rows = [
        WorkdayIndexPosting(
            external_path=f"/job/Software-Engineer_R{number}",
            title="Software Engineer",
            posted_on="Posted Today" if number < recent_candidates else "Posted 30+ Days Ago",
        )
        for number in range(1644)
    ]
    scanner = FakeScanner(_index_result(target.target_identity, rows))
    waits = []

    class CheckingHydrator(FakeHydrator):
        def hydrate_paths(self, target, paths):
            assert scanner.closed
            assert waits == [20.0]
            return super().hydrate_paths(target, paths)

    hydrator = CheckingHydrator()
    monkeypatch.setattr(workday_production.time, "sleep", waits.append)
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: scanner,
        hydration_factory=lambda _: hydrator,
    )
    result = collector.collect(target.source_target())
    assert result.status is CollectionStatus.SUCCESS
    assert result.raw_postings_received == 1644
    assert collector.last_counts["candidate_paths"] == recent_candidates
    if recent_candidates:
        assert hydrator.paths == [row.external_path for row in rows[:recent_candidates]]
        assert collector.last_counts["hpe_post_scan_cooldown_seconds"] == 20.0
    else:
        assert hydrator.paths is None
        assert waits == []


def test_throttled_itw_index_does_not_restart_full_collection():
    registry = load_production_registry(REGISTRY)
    target = next(
        t for t in registry.targets if t.source == "workday"
        and t.source_target().board_id == ITW_BOARD_ID
    )
    index = _index_result(
        target.target_identity, [],
        status=CollectionStatus.RATE_LIMITED,
        errors=["broad offset 160: HTTP 429"],
    )
    hydrator = FakeHydrator()
    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: FakeScanner(index),
        hydration_factory=lambda _: hydrator,
    )
    result = collector.collect(target.source_target())
    assert result.status is CollectionStatus.RATE_LIMITED
    assert result.errors == index.errors
    assert not collector.last_counts["fallback_full_collection"]
    assert not hydrator.full_called
    assert hydrator.paths is None



@pytest.mark.parametrize(
    ("mode", "code", "expected_status", "expected_requests", "expected_rows"),
    [
        ("first", 429, CollectionStatus.RATE_LIMITED, [("broad", 0)], 0),
        ("late", 429, CollectionStatus.RATE_LIMITED, [("broad", 0), ("broad", 20)], 20),
        ("partition", 429, CollectionStatus.RATE_LIMITED, [("broad", 0), ("a", 0)], 20),
        ("first", 403, CollectionStatus.FORBIDDEN, [("broad", 0)], 0),
        ("first", 404, CollectionStatus.INVALID_TARGET, [("broad", 0)], 0),
        ("late", 403, CollectionStatus.FORBIDDEN, [("broad", 0), ("broad", 20)], 20),
        ("late", 401, CollectionStatus.AUTHENTICATION_FAILURE, [("broad", 0), ("broad", 20)], 20),
    ],
)
def test_terminal_listing_never_restarts_production_collector(
    monkeypatch, mode, code, expected_status, expected_requests, expected_rows
):
    registry = load_production_registry(REGISTRY)
    board = next(
        t for t in registry.targets
        if t.target_identity == "workday:ncr.wd1.myworkdayjobs.com:ncr:ext_us"
    )
    calls, waits = [], []
    hydrator = FakeHydrator()
    monkeypatch.setattr(workday_index.time, "sleep", waits.append)
    if mode == "partition":
        monkeypatch.setattr(workday_index, "CAP_TOTAL", 20)

    def handler(request):
        assert request.method == "POST"
        payload = json.loads(request.content)
        group = (payload["appliedFacets"].get("jobFamilyGroup") or ["broad"])[0]
        offset = payload["offset"]
        calls.append((group, offset))
        if mode == "first" or group != "broad" or offset:
            return httpx.Response(code, headers={"Retry-After": "60"})
        return httpx.Response(200, json={
            "total": 20 if mode == "partition" else 21,
            "facets": [{"facetParameter": "jobFamilyGroup", "values": [
                {"id": "a", "count": 14}, {"id": "b", "count": 10},
            ]}],
            "jobPostings": [
                {"externalPath": f"/job/Engineer_R{i}", "title": "Engineer"}
                for i in range(20)
            ],
        })

    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[SearchBrief(client_id="fixture", target_roles=["Engineer"])],
        detail_concurrency=4,
        scanner_factory=lambda: workday_index.WorkdayIndexScanner(
            httpx.Client(transport=httpx.MockTransport(handler)), delay=0
        ),
        hydration_factory=lambda _: hydrator,
    )
    result = collector.collect(board.source_target())

    assert calls == expected_requests
    assert waits == []
    assert result.status is expected_status
    assert result.raw_postings_received == expected_rows
    assert result.jobs == []
    assert result.errors
    assert not hydrator.full_called and hydrator.paths is None
    assert collector.last_counts["fallback_full_collection"] is False


def test_short_retry_after_recovers_same_listing_page_without_fallback(monkeypatch):
    registry = load_production_registry(REGISTRY)
    board = next(t for t in registry.targets
                 if t.target_identity == "workday:ncr.wd1.myworkdayjobs.com:ncr:ext_us")
    calls, waits = [], []
    hydrator = FakeHydrator()
    monkeypatch.setattr(workday_index.time, "sleep", waits.append)

    def handler(request):
        offset = json.loads(request.content)["offset"]
        calls.append(offset)
        if offset == 20 and calls.count(offset) == 1:
            return httpx.Response(429, headers={"Retry-After": "8"})
        return httpx.Response(200, json={
            "total": 21,
            "jobPostings": [
                {"externalPath": f"/job/Engineer_R{i}", "title": "Engineer"}
                for i in range(offset, min(offset + 20, 21))
            ],
        })

    collector = workday_production.IndexFirstWorkdayCollector(
        registry=registry,
        briefs=[],
        detail_concurrency=4,
        scanner_factory=lambda: workday_index.WorkdayIndexScanner(
            httpx.Client(transport=httpx.MockTransport(handler)), delay=0
        ),
        hydration_factory=lambda _: hydrator,
    )
    result = collector.collect(board.source_target())
    assert calls == [0, 20, 20]
    assert waits == [8.0]
    assert result.status is CollectionStatus.SUCCESS
    assert result.raw_postings_received == 21
    assert hydrator.paths is None and not hydrator.full_called


def test_index_first_reports_safe_detail_rejection_without_changing_candidate_result():
    from job_scout.collectors.workday import WorkdayCollector

    registry, production_target = _target()
    path = "/job/example/Software-Engineer_R1"
    index = _index_result(
        production_target.target_identity,
        [WorkdayIndexPosting(external_path=path, title="Software Engineer", posted_on="Posted Today")],
    )
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"jobPostingInfo": {"title": "Software Engineer"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = workday_production.IndexFirstWorkdayCollector(
            registry=registry,
            briefs=[SearchBrief(client_id="client-a", target_roles=["Software Engineer"])],
            detail_concurrency=1,
            scanner_factory=lambda: FakeScanner(index),
            hydration_factory=lambda _concurrency: WorkdayCollector(client, delay=0),
        )
        result = collector.collect(production_target.source_target())
    assert calls == ["GET"]
    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs == []
    assert result.errors == [f"detail {path}: ValueError"]
    assert collector.last_counts["candidate_paths"] == 1
    assert collector.last_counts["detail_attempts"] == 1
    assert collector.last_counts["normalized"] == 0
    assert collector.last_counts["detail_rejected_missing_requisition_id"] == 1
