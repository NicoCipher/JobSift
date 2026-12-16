"""Workday false-empty listing regression. All requests use a mock transport."""
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from job_scout import workday_index, workday_production
from job_scout.collectors.workday import WorkdayCollector
from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import load_production_registry
from job_scout.shard_fanin import _validate_invalidation_coverage

ALTO = "alto.wd1.myworkdayjobs.com:alto:Alto_External_Career_Site"
REGISTRY = "config/source_registries/production_active_v1.json"


@pytest.mark.parametrize(("payload", "authoritative"), [
    ({"total": 0}, False),
    ({"total": 0, "jobPostings": None}, False),
    ({"total": 0, "jobPostings": {}}, False),
    ({"total": 0, "jobPostings": False}, False),
    ({"total": 0, "jobPostings": ""}, False),
    ({"total": 0, "jobPostings": 0}, False),
    ({"total": False, "jobPostings": []}, False),
    ({"total": 0, "jobPostings": []}, True),
])
def test_workday_listing_needs_exact_empty_array_and_integer_total(payload, authoritative):
    registry = load_production_registry(Path(REGISTRY))
    target = next(t for t in registry.targets if t.source_target().board_id == ALTO)
    source_target = target.source_target()
    calls = []

    def respond(request):
        assert request.method == "POST" and request.url.host == "alto.wd1.myworkdayjobs.com"
        assert request.url.path == "/wday/cxs/alto/Alto_External_Career_Site/jobs"
        calls.append(request.method)
        return httpx.Response(200, json=payload)

    def client():
        return httpx.Client(transport=httpx.MockTransport(respond))

    def no_fallback(_concurrency):
        pytest.fail("malformed first page cannot cause a second read of the same listing")

    adapter = workday_production.IndexFirstWorkdayCollector(
        registry=registry, briefs=[], detail_concurrency=1,
        scanner_factory=lambda: workday_index.WorkdayIndexScanner(client(), delay=0),
        hydration_factory=no_fallback,
    )
    expected = CollectionStatus.SUCCESS if authoritative else CollectionStatus.PARSE_FAILURE
    index_result = adapter.collect(source_target)
    assert index_result.status is expected and len(calls) == 1
    with client() as direct_client:
        direct_result = WorkdayCollector(direct_client, delay=0).collect(source_target)
    assert direct_result.status is expected and len(calls) == 2

    def check_invalidation(result):
        _validate_invalidation_coverage(
            registry=registry,
            artifacts=[SimpleNamespace(targets=[SimpleNamespace(
                target_identity=target.target_identity, source=result.source, status=result.status,
            )])],
            invalidated_identities=[("workday", ALTO, "synthetic-retained-id")],
        )

    for result in (index_result, direct_result):
        if authoritative:
            check_invalidation(result)
        else:
            with pytest.raises(ValueError, match="requires successful authoritative target collection"):
                check_invalidation(result)


def test_non_shape_index_error_keeps_existing_full_fallback():
    registry = load_production_registry(Path(REGISTRY))
    target = next(t for t in registry.targets if t.source_target().board_id == ALTO)
    requests = []

    def serve_index(request):
        requests.append(("index", request.method))
        return httpx.Response(200, content=b"not-json")

    def serve_fallback(request):
        requests.append(("fallback", request.method))
        return httpx.Response(200, json={"total": 0, "jobPostings": []})

    adapter = workday_production.IndexFirstWorkdayCollector(
        registry=registry, briefs=[], detail_concurrency=1,
        scanner_factory=lambda: workday_index.WorkdayIndexScanner(
            httpx.Client(transport=httpx.MockTransport(serve_index)), delay=0,
        ),
        hydration_factory=lambda _concurrency: WorkdayCollector(
            httpx.Client(transport=httpx.MockTransport(serve_fallback)), delay=0,
        ),
    )
    outcome = adapter.collect(target.source_target())
    assert outcome.status is CollectionStatus.SUCCESS
    assert requests == [("index", "POST"), ("fallback", "POST")]
