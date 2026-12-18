"""Mocked first-page Workday diagnostics, with no provider or repository access."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from job_scout.collectors.workday import WorkdayCollector
from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
)
from job_scout.shard_collection import collect_shard
from job_scout.workday_index import WorkdayIndexScanner, WorkdayIndexTargetResult
from job_scout.workday_production import IndexFirstWorkdayCollector

ALTO = "alto.wd1.myworkdayjobs.com:alto:Alto_External_Career_Site"
FUZE = "alto.wd1.myworkdayjobs.com:alto:FuzeHealthCareerSite"
OTHER = "external.wd5.myworkdayjobs.com:external:external"
SECRET = "fixture-private-header-body-and-exception"
FIELD = "index_first_page_failure_class"
START = datetime(2026, 12, 15, 8, tzinfo=UTC)


def _exercise(board, mode):
    host, tenant, site = board.split(":")
    target = ProductionTarget(
        target_identity=f"workday:{board}", source="workday", company_hint="Synthetic Example",
        coordinates={"host": host, "tenant": tenant, "site": site},
    )
    registry = ProductionSourceRegistry(
        registry_id="synthetic-registry", target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64, health_evidence_updated_at=START.isoformat(),
        target_counts_by_source={"workday": 1}, targets=[target],
    )
    manifest = build_shard_manifest(registry, shard_counts_by_source={"workday": 1})
    index_requests, fallback_requests = [], []

    def index(request):
        assert request.method == "POST" and request.url.path == f"/wday/cxs/{tenant}/{site}/jobs"
        index_requests.append(json.loads(request.content)["offset"])
        if mode == "transport":
            raise httpx.ReadTimeout(SECRET, request=request)
        if mode == "shape":
            return httpx.Response(200, json={"total": 0, "jobPostings": {"detail": SECRET}})
        if mode == "healthy":
            return httpx.Response(200, json={"total": 0, "jobPostings": []})
        return httpx.Response(mode, text=SECRET, headers={"x-fixture": SECRET})

    def fallback(request):
        assert request.method == "POST" and request.url.path == f"/wday/cxs/{tenant}/{site}/jobs"
        fallback_requests.append(json.loads(request.content)["offset"])
        return httpx.Response(429, text=SECRET)

    def make_collector(_):
        return IndexFirstWorkdayCollector(
            registry=registry, briefs=[], detail_concurrency=1,
            scanner_factory=lambda: WorkdayIndexScanner(
                httpx.Client(transport=httpx.MockTransport(index)), delay=0,
            ),
            hydration_factory=lambda _: WorkdayCollector(
                httpx.Client(transport=httpx.MockTransport(fallback)), delay=0,
            ),
        )

    stamps = iter(START + timedelta(seconds=i) for i in range(4))
    with patch("job_scout.workday_index.time.sleep"):
        artifact = collect_shard(
            registry=registry, manifest=manifest, shard_id=manifest.shards[0].shard_id,
            collector_factory=make_collector, now=lambda: next(stamps), monotonic=lambda: 0,
        )
    result = artifact.targets[0]
    report = artifact.model_dump_json()
    assert SECRET not in report and "ReadTimeout" not in report
    assert not result.jobs
    return result, index_requests, fallback_requests


def test_exact_workday_routes_explain_other_first_page_failures_without_more_requests():
    for board, mode, expected, index_count, fallback_count, last_status in (
        (ALTO, 422, "http_other_4xx", 1, 3, "rate_limited"),
        (FUZE, 422, "http_other_4xx", 1, 3, "rate_limited"),
        (ALTO, 302, "http_unexpected_status", 1, 3, "rate_limited"),
        (FUZE, "transport", "transport", 3, 3, "rate_limited"),
        (ALTO, "shape", "invalid_shape", 1, 0, "parse_failure"),
    ):
        result, index, fallback = _exercise(board, mode)
        assert result.status == last_status
        assert result.telemetry[FIELD] == expected
        assert index == [0] * index_count and fallback == [0] * fallback_count


def test_existing_index_counts_terminal_and_unrelated_routes_keep_current_telemetry():
    for board, mode, index_count, fallback_count in (
        (OTHER, 422, 1, 3), (ALTO, 503, 3, 3), (FUZE, 429, 3, 0), (ALTO, "healthy", 1, 0),
    ):
        result, index, fallback = _exercise(board, mode)
        assert FIELD not in result.telemetry
        assert index == [0] * index_count and fallback == [0] * fallback_count
        if mode == 503:
            assert result.telemetry["index_http_5xx_errors"] == 1
        if mode == 429:
            assert result.telemetry["index_http_429_errors"] == 1
        if mode == "healthy":
            assert result.status == "success"


def test_first_page_class_cannot_be_injected_into_standalone_index_artifact():
    row = WorkdayIndexTargetResult(
        target_identity=f"workday:{ALTO}", status="provider_error", started_at=START,
        completed_at=START, runtime_ms=0, provider_rows_seen=0, errors=["synthetic"],
    )
    payload = row.model_dump()
    assert not any("failure_class" in field for field in payload)
    assert row.first_page_failure_class is None
    try:
        WorkdayIndexTargetResult.model_validate(payload | {"first_page_failure_class": "transport"})
    except ValidationError:
        return
    raise AssertionError("standalone index artifacts must reject an unhashed class field")
