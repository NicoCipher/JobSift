from __future__ import annotations

import json
import threading
import time
import uuid
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from job_scout.collectors import workday
from job_scout.collectors.workday import WorkdayCollector
from job_scout.domain.models import (
    CollectionStatus,
    RemoteStatus,
    SourceTarget,
    WorkdayTargetConfig,
)

CONFIG = WorkdayTargetConfig(host="acme.wd1.myworkdayjobs.com", tenant="acme", site="External")
TARGET = SourceTarget(board_id=CONFIG.board_id, company="Acme", employer_id="acme", workday=CONFIG)
LIVE_DETAIL = json.loads(
    (Path(__file__).parent / "fixtures/workday_detail_bigcommerce.json").read_text()
)


def posting(path: str) -> dict[str, str]:
    return {"externalPath": path}


def detail(path: str, job_id: str | None = None) -> dict:
    return {
        "jobPostingInfo": {
            "jobReqId": job_id or path.rsplit("_", 1)[-1],
            "title": "Technical Support Engineer",
            "hiringOrganization": {"descriptor": "Acme Holdings"},
            "jobDescription": "<p>Investigate customer incidents.</p>",
            "externalPath": path,
            "externalUrl": f"https://{CONFIG.host}/en-US/{CONFIG.site}{path}?source=board",
            "location": "Austin, TX, United States",
            "additionalLocations": [{"descriptor": "Remote, United States"}],
            "country": {"descriptor": "United States of America"},
            "remoteType": "Remote",
            "timeType": "Full time",
            "startDate": "2026-09-05",
            "posted": True,
            "postedOn": "Posted Today",
        }
    }


def client_for_pages(pages: dict[tuple[str, int], dict], details: dict[str, dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            payload = json.loads(request.content)
            group = (payload["appliedFacets"].get("jobFamilyGroup") or ["broad"])[0]
            return httpx.Response(200, json=pages[(group, payload["offset"])], request=request)
        path = request.url.path.split(CONFIG.site, 1)[-1]
        return httpx.Response(200, json=details[path], request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_normal_pagination_normalizes_cxs_evidence() -> None:
    first = "/job/Austin-TX/Support-Engineer_R1"
    second = "/job/Remote/Support-Engineer_R2"
    pages = {
        ("broad", 0): {"total": 21, "facets": [], "jobPostings": [posting(first)] * 20},
        ("broad", 20): {"total": 21, "jobPostings": [posting(second)]},
    }
    # The duplicate first-page rows are deliberately a provider inconsistency;
    # provider-ID union retains one row and collection stays partial below.
    result = WorkdayCollector(
        client_for_pages(pages, {first: detail(first), second: detail(second)}), delay=0
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARTIAL
    assert len(result.jobs) == 2
    job = next(job for job in result.jobs if job.source_job_id == "R1")
    assert job.source_board_id == CONFIG.board_id
    assert job.company == "Acme Holdings"
    assert job.employer_id == "acme"
    assert job.id == str(uuid.uuid5(uuid.NAMESPACE_URL, f"workday:{CONFIG.board_id}:R1"))
    assert str(job.job_url).endswith("/Support-Engineer_R1")
    assert job.apply_url is None
    assert job.description_text == "Investigate customer incidents."
    assert job.country == "United States"
    assert job.remote_status is RemoteStatus.REMOTE
    assert job.posted_at and job.posted_at.isoformat() == "2026-09-05T00:00:00+00:00"
    assert job.updated_at is None


@pytest.mark.parametrize(
    ("overrides", "provider_id", "remote", "employment"),
    [
        ({}, "3100", RemoteStatus.REMOTE, "full_time"),
        (
            {"location": "Pittsburgh, PA, United States", "remoteType": None},
            "JR102834",
            RemoteStatus.UNKNOWN,
            "full_time",
        ),
        (
            {"location": "Remote - Nationwide", "country": None, "remoteType": "Remote"},
            "R-100673",
            RemoteStatus.REMOTE,
            "full_time",
        ),
        (
            {
                "location": "Toronto, Canada",
                "country": {"descriptor": "Canada"},
                "remoteType": "Hybrid",
                "timeType": "Part time",
            },
            "INT-1",
            RemoteStatus.HYBRID,
            "part_time",
        ),
        (
            {
                "location": "Austin, TX, United States",
                "additionalLocations": [
                    {"descriptor": "New York, NY, United States"},
                    {"descriptor": "Remote, United States"},
                ],
                "remoteType": "In-Office",
            },
            "MULTI-1",
            RemoteStatus.ONSITE,
            "full_time",
        ),
    ],
)
def test_live_detail_shapes_without_external_path_normalize(
    overrides, provider_id, remote, employment
) -> None:
    body = deepcopy(LIVE_DETAIL)
    info = body["jobPostingInfo"]
    info.update(overrides)
    info["jobReqId"] = provider_id
    path = "/job/United-States---Remote/Technical-Support-Representative--US-_3100"

    # Bind the archived payload to its actual coordinates, not the unrelated Acme fixture.
    captured = WorkdayTargetConfig(
        host="bigcommerce.wd12.myworkdayjobs.com", tenant="bigcommerce", site="Commerce",
    )
    target = SourceTarget(board_id=captured.board_id, company="BigCommerce", workday=captured)
    job = WorkdayCollector(delay=0)._normalize(body, target, captured, path)

    assert job.source_job_id == provider_id
    assert job.source_board_id == captured.board_id
    assert str(job.job_url) == info["externalUrl"]
    assert job.apply_url is None and job.updated_at is None
    assert job.remote_status is remote
    assert job.employment_type and job.employment_type.value == employment
    assert job.posted_at and job.posted_at.isoformat() == "2025-11-19T00:00:00+00:00"


def test_conflicting_detail_external_path_is_still_quarantined() -> None:
    body = deepcopy(LIVE_DETAIL)
    body["jobPostingInfo"]["externalPath"] = "/job/other/R1"

    with pytest.raises(ValueError, match="externalPath"):
        WorkdayCollector(delay=0)._normalize(body, TARGET, CONFIG, "/job/expected/R1")


def test_detail_read_timeout_retries_then_normalizes() -> None:
    path = "/job/Remote/Support_R1"
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "POST":
            return httpx.Response(
                200, json={"total": 1, "facets": [], "jobPostings": [posting(path)]}
            )
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("temporary read timeout", request=request)
        return httpx.Response(200, json=detail(path), request=request)

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0
    ).collect(TARGET)

    assert result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in result.jobs] == ["R1"]
    assert attempts == 2


def test_exhausted_detail_timeouts_are_partial_and_later_jobs_continue() -> None:
    failed = "/job/Remote/Support_R1"
    healthy = "/job/Remote/Support_R2"
    attempts: dict[str, int] = {failed: 0, healthy: 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"total": 2, "facets": [], "jobPostings": [posting(failed), posting(healthy)]},
            )
        path = request.url.path.split(CONFIG.site, 1)[-1]
        attempts[path] += 1
        if path == failed:
            raise httpx.ReadTimeout("persistent read timeout", request=request)
        return httpx.Response(200, json=detail(path), request=request)

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARTIAL
    assert [job.source_job_id for job in result.jobs] == ["R2"]
    assert attempts == {failed: 3, healthy: 1}
    assert any("network ReadTimeout" in error for error in result.errors)


def test_permanent_http_failures_keep_existing_semantics() -> None:
    invalid = WorkdayCollector(
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(404, request=request))
        ),
        delay=0,
    ).collect(TARGET)
    assert invalid.status is CollectionStatus.INVALID_TARGET

    failed = "/job/Remote/Support_R1"
    healthy = "/job/Remote/Support_R2"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"total": 2, "facets": [], "jobPostings": [posting(failed), posting(healthy)]},
            )
        path = request.url.path.split(CONFIG.site, 1)[-1]
        return (
            httpx.Response(404, request=request)
            if path == failed
            else httpx.Response(200, json=detail(path), request=request)
        )

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0
    ).collect(TARGET)
    assert result.status is CollectionStatus.PARTIAL
    assert [job.source_job_id for job in result.jobs] == ["R2"]
    assert f"detail {failed}: HTTP 404" in result.errors


@pytest.mark.parametrize("exception_type", [httpx.ConnectError, httpx.ReadTimeout])
def test_exhausted_broad_network_failures_are_not_parse_failures(
    exception_type: type[Exception],
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise exception_type("transient transport failure", request=request)

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0
    ).collect(TARGET)

    assert attempts == workday.RETRIES + 1
    assert result.status is CollectionStatus.NETWORK_FAILURE
    assert result.errors == [
        f"broad offset 0: network {exception_type.__name__}: transient transport failure"
    ]


@pytest.mark.parametrize(
    ("status_code", "expected_status", "expected_attempts"),
    [
        (429, CollectionStatus.RATE_LIMITED, workday.RETRIES + 1),
        (500, CollectionStatus.PROVIDER_ERROR, workday.RETRIES + 1),
        (404, CollectionStatus.INVALID_TARGET, 1),
    ],
)
def test_broad_http_failures_keep_terminal_status_semantics(
    status_code: int, expected_status: CollectionStatus, expected_attempts: int
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status_code, request=request)

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0
    ).collect(TARGET)

    assert attempts == expected_attempts
    assert result.status is expected_status
    assert result.errors == [f"broad offset 0: HTTP {status_code}"]


def test_broad_non_json_response_is_a_parse_failure() -> None:
    result = WorkdayCollector(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=b"not json", request=request)
            )
        ),
        delay=0,
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARSE_FAILURE
    assert result.errors == ["broad offset 0: response is not JSON"]


@pytest.mark.parametrize("body", [{"jobPostings": []}, {"total": "1", "jobPostings": []}])
def test_broad_missing_or_invalid_total_is_a_parse_failure(body: dict) -> None:
    result = WorkdayCollector(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body, request=request)
            )
        ),
        delay=0,
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARSE_FAILURE
    assert result.errors == ["broad offset 0: response has no non-negative integer total"]


def test_capped_board_recovers_safe_job_family_group_union(monkeypatch) -> None:
    monkeypatch.setattr(workday, "CAP_TOTAL", 3)
    first = "/job/A/Support_R1"
    second = "/job/B/Support_R2"
    third = "/job/C/Support_R3"
    fourth = "/job/D/Support_R4"
    pages = {
        ("broad", 0): {
            "total": 3,
            "jobPostings": [posting(first), posting(second), posting(third)],
            "facets": [
                {
                    "facetParameter": "jobFamilyGroup",
                    "values": [
                        {"id": "engineering", "descriptor": "Engineering", "count": 2},
                        {"id": "sales", "descriptor": "Sales", "count": 2},
                    ],
                }
            ],
        },
        ("engineering", 0): {"total": 2, "jobPostings": [posting(first), posting(second)]},
        ("sales", 0): {"total": 2, "jobPostings": [posting(third), posting(fourth)]},
    }
    details = {path: detail(path) for path in (first, second, third, fourth)}
    collector = WorkdayCollector(client_for_pages(pages, details), delay=0)

    result = collector.collect(TARGET)

    assert result.status is CollectionStatus.SUCCESS
    assert {job.source_job_id for job in result.jobs} == {"R1", "R2", "R3", "R4"}
    assert collector.last_counts["coverage_mode"] == "job_family_group_partition"
    assert collector.last_counts["paths_discovered"] == 4


def test_capped_board_without_safe_partition_contract_is_partial(monkeypatch) -> None:
    monkeypatch.setattr(workday, "CAP_TOTAL", 3)
    paths = [f"/job/A/Support_R{number}" for number in range(1, 4)]
    pages = {
        ("broad", 0): {
            "total": 3,
            "jobPostings": [posting(path) for path in paths],
            "facets": [],
        }
    }
    result = WorkdayCollector(
        client_for_pages(pages, {path: detail(path) for path in paths}), delay=0
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARTIAL
    assert len(result.jobs) == 3
    assert "no safe jobFamilyGroup" in result.errors[0]


def test_partition_provider_id_overlap_is_partial(monkeypatch) -> None:
    monkeypatch.setattr(workday, "CAP_TOTAL", 3)
    first = "/job/A/Support_R1"
    second = "/job/B/Support_R2"
    third = "/job/C/Support_R3"
    pages = {
        ("broad", 0): {
            "total": 3,
            "jobPostings": [posting(first), posting(second), posting(third)],
            "facets": [
                {
                    "facetParameter": "jobFamilyGroup",
                    "values": [
                        {"id": "one", "descriptor": "One", "count": 2},
                        {"id": "two", "descriptor": "Two", "count": 2},
                    ],
                }
            ],
        },
        ("one", 0): {"total": 2, "jobPostings": [posting(first), posting(second)]},
        ("two", 0): {"total": 2, "jobPostings": [posting(second), posting(third)]},
    }
    result = WorkdayCollector(
        client_for_pages(
            pages,
            {
                first: detail(first),
                second: detail(second),
                third: detail(third, "R2"),
            },
        ),
        delay=0,
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARTIAL
    assert {job.source_job_id for job in result.jobs} == {"R1", "R2"}
    assert any("overlap by provider jobReqId" in error for error in result.errors)


def test_repeated_page_signature_stops_before_cap_boundary() -> None:
    paths = [f"/job/A/Support_R{number}" for number in range(20)]
    pages = {
        ("broad", 0): {"total": 21, "facets": [], "jobPostings": [posting(path) for path in paths]},
        ("broad", 20): {"total": 21, "jobPostings": [posting(path) for path in paths]},
    }
    result = WorkdayCollector(
        client_for_pages(pages, {path: detail(path) for path in paths}), delay=0
    ).collect(TARGET)

    assert result.status is CollectionStatus.PARTIAL
    assert any("repeated page signature" in error for error in result.errors)


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (SourceTarget(board_id="acme", company="Acme"), "requires explicit"),
        (
            SourceTarget(board_id="wrong", company="Acme", workday=CONFIG),
            "board_id must equal",
        ),
    ],
)
def test_explicit_target_configuration_is_required(target: SourceTarget, message: str) -> None:
    result = WorkdayCollector(delay=0).collect(target)

    assert result.status is CollectionStatus.INVALID_TARGET
    assert message in result.errors[0]


@pytest.mark.parametrize("value", [0, 9, True, 1.5])
def test_detail_concurrency_is_bounded(value) -> None:
    with pytest.raises(ValueError, match="detail_concurrency"):
        WorkdayCollector(delay=0, detail_concurrency=value)


def test_bounded_detail_concurrency_preserves_deterministic_output_order() -> None:
    paths = [f"/job/Remote/Support_R{number}" for number in range(1, 9)]
    active = 0
    max_active = 0
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "total": len(paths),
                    "facets": [],
                    "jobPostings": [posting(path) for path in paths],
                },
                request=request,
            )
        path = request.url.path.split(CONFIG.site, 1)[-1]
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            # Reverse completion order enough to prove executor scheduling does
            # not leak into normalized artifact ordering.
            suffix = int(path.rsplit("R", 1)[-1])
            time.sleep((9 - suffix) * 0.002)
            return httpx.Response(200, json=detail(path), request=request)
        finally:
            with lock:
                active -= 1

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)),
        delay=0,
        detail_concurrency=4,
    ).collect(TARGET)

    assert result.status is CollectionStatus.SUCCESS
    assert 2 <= max_active <= 4
    assert [job.source_job_id for job in result.jobs] == [
        f"R{number}" for number in range(1, 9)
    ]
def test_path_hydration_skips_board_search_and_dedupes_requested_paths() -> None:
    first = "/job/Remote/Software-Engineer_R1"
    second = "/job/Remote/Backend-Engineer_R2"
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        assert request.method == "GET"
        path = request.url.path.split(CONFIG.site, 1)[-1]
        return httpx.Response(200, json=detail(path), request=request)

    collector = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)),
        delay=0,
        detail_concurrency=2,
    )
    result = collector.hydrate_paths(TARGET, [first, second, first])

    assert result.status is CollectionStatus.SUCCESS
    assert result.raw_postings_received == 2
    assert {job.source_job_id for job in result.jobs} == {"R1", "R2"}
    assert collector.last_path_ids == {first: "R1", second: "R2"}
    assert len(requests) == 2
    assert all(method == "GET" for method, _ in requests)


def test_path_hydration_rejects_invalid_paths_without_network() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid hydration input must not reach the network")

    result = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)),
        delay=0,
    ).hydrate_paths(TARGET, ["https://example.test/job/R1"])

    assert result.status is CollectionStatus.INVALID_TARGET
    assert result.jobs == []
    assert result.errors == ["path hydration contains 1 invalid externalPath values"]


HPE_CONFIG = WorkdayTargetConfig(
    host="hpe.wd5.myworkdayjobs.com", tenant="hpe", site="wfmathpe"
)
HPE_TARGET = SourceTarget(board_id=HPE_CONFIG.board_id, company="HPE", workday=HPE_CONFIG)


def test_hpe_detail_requests_stay_serial_and_honor_retry_after(monkeypatch) -> None:
    waits = []
    requests = []
    paths = [f"/job/Remote/Software-Engineer_R{i}" for i in range(17)]
    current_thread = threading.get_ident()
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request: httpx.Request) -> httpx.Response:
        assert threading.get_ident() == current_thread
        path = request.url.path.split("/wfmathpe", 1)[1]
        requests.append(path)
        if path == paths[2] and requests.count(path) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        info = detail(path)
        info["jobPostingInfo"]["externalUrl"] = f"https://{HPE_CONFIG.host}/wfmathpe{path}"
        return httpx.Response(200, json=info)

    collector = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0, detail_concurrency=8
    )
    result = collector.hydrate_paths(HPE_TARGET, paths)

    assert result.status is CollectionStatus.SUCCESS
    assert requests == paths[:3] + paths[2:]
    assert waits == [2.0, 2.0, 20.0] + [2.0] * 14
    assert [job.source_job_id for job in result.jobs] == [f"R{i}" for i in range(17)]
    assert collector.last_counts["detail_attempts"] == 17


@pytest.mark.parametrize(
    ("headers", "codes", "expected_waits"),
    [
        ({}, [429, 429, 429], [20.0, 40.0]),
        ({"Retry-After": "60"}, [429, 429], [60.0]),
        ({"Retry-After": "91"}, [429], []),
        ({"Retry-After": "9" * 5000}, [429], []),
        ({"Retry-After": "nonsense"}, [429, 503, 503], [20.0, 40.0]),
    ],
)
def test_hpe_persistent_429_defers_without_treating_collection_as_complete(
    monkeypatch, headers, codes, expected_waits
) -> None:
    waits = []
    requests = []
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(codes[len(requests) - 1], headers=headers)

    collector = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0, detail_concurrency=4
    )
    result = collector.hydrate_paths(HPE_TARGET, ["/job/A", "/job/B", "/job/C"])

    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs == []
    assert len(requests) == len(codes)
    assert all(path.endswith("/job/A") for path in requests)
    assert waits == expected_waits
    assert collector.last_counts["detail_attempts"] == 1
    assert collector.last_counts["rate_limit_deferred_details"] == 2
    assert "HTTP 429" in result.errors[0]


def test_hpe_honors_longer_retry_after_and_resumes_the_same_detail(monkeypatch) -> None:
    waits = []
    requests = []
    paths = ["/job/Software-Engineer_R1", "/job/Software-Engineer_R2"]
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/wfmathpe", 1)[1]
        requests.append(path)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        payload = detail(path)
        payload["jobPostingInfo"]["externalUrl"] = f"https://{HPE_CONFIG.host}/wfmathpe{path}"
        return httpx.Response(200, json=payload)

    collector = WorkdayCollector(httpx.Client(transport=httpx.MockTransport(handler)), delay=0)
    result = collector.hydrate_paths(HPE_TARGET, paths)
    assert requests == [paths[0], *paths]
    assert waits == [60.0, 2.0]
    assert result.status is CollectionStatus.SUCCESS
    assert len(result.jobs) == 2
    assert collector.last_counts["hpe_detail_429_responses"] == 1
    assert collector.last_counts["hpe_detail_retry_wait_seconds"] == 60.0


def test_hpe_retry_budget_is_shared_by_all_detail_paths(monkeypatch) -> None:
    waits = []
    requests = []
    paths = ["/job/Software-Engineer_R1", "/job/Software-Engineer_R2", "/job/Unattempted"]
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/wfmathpe", 1)[1]
        requests.append(path)
        if requests.count(path) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        payload = detail(path)
        payload["jobPostingInfo"]["externalUrl"] = f"https://{HPE_CONFIG.host}/wfmathpe{path}"
        return httpx.Response(200, json=payload)

    collector = WorkdayCollector(httpx.Client(transport=httpx.MockTransport(handler)), delay=0)
    result = collector.hydrate_paths(HPE_TARGET, paths)
    assert requests == [paths[0], paths[0], paths[1]]
    assert waits == [60.0, 2.0]
    assert result.status is CollectionStatus.PARTIAL
    assert [job.source_job_id for job in result.jobs] == ["R1"]
    assert collector.last_counts["hpe_detail_retry_budget_exhausted"] is True
    assert collector.last_counts["rate_limit_deferred_details"] == 1


def test_retry_after_accepts_http_date_and_expired_or_invalid_values(monkeypatch) -> None:
    from datetime import UTC, datetime

    class Frozen(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 4, 2, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(workday, "datetime", Frozen)
    assert WorkdayCollector._retry_after_seconds("Fri, 04 Dec 2026 02:00:08 GMT") == 8
    assert WorkdayCollector._retry_after_seconds("Fri, 04 Dec 2026 01:59:55 GMT") == 0
    assert WorkdayCollector._retry_after_seconds(None) == 0



@pytest.mark.parametrize(
    ("host", "tenant", "site"),
    [
        ("transamerica.wd5.myworkdayjobs.com", "transamerica", "US"),
        ("hitachi.wd1.myworkdayjobs.com", "hitachi", "hitachi"),
        ("taylor.wd1.myworkdayjobs.com", "taylor", "external"),
        ("kiongroup.wd3.myworkdayjobs.com", "kiongroup", "kiongroup"),
        ("ncr.wd1.myworkdayjobs.com", "ncr", "ext_us"),
        ("abbott.wd5.myworkdayjobs.com", "abbott", "abbottcareers"),
        ("duckcreek.wd1.myworkdayjobs.com", "duckcreek", "duckcreekcareers"),
        ("fifththird.wd5.myworkdayjobs.com", "fifththird", "53careers"),
        ("greystar.wd1.myworkdayjobs.com", "greystar", "external"),
        ("mckesson.wd3.myworkdayjobs.com", "mckesson", "external_careers"),
        ("relx.wd3.myworkdayjobs.com", "relx", "relx"),
    ],
)
def test_observed_throttled_boards_serialize_and_respect_provider_retry_after(
    monkeypatch, host, tenant, site
) -> None:
    config = WorkdayTargetConfig(host=host, tenant=tenant, site=site)
    target = SourceTarget(board_id=config.board_id, company=tenant, workday=config)
    paths = [f"/job/Remote/Software-Engineer_R{i}" for i in range(4)]
    calls, waits = [], []
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request):
        path = "/job/" + request.url.path.partition("/job/")[2]
        calls.append(path)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "8"})
        payload = detail(path)
        payload["jobPostingInfo"]["externalUrl"] = f"https://{host}/{site}{path}"
        return httpx.Response(200, json=payload)

    collector = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0, detail_concurrency=4
    )
    result = collector.hydrate_paths(target, paths)
    assert calls == [paths[0], *paths]
    assert waits == [8.0, 1.0, 1.0, 1.0]
    assert result.status is CollectionStatus.SUCCESS
    assert [job.source_job_id for job in result.jobs] == [f"R{i}" for i in range(4)]


@pytest.mark.parametrize("retry_after", ["41", "86400"])
@pytest.mark.parametrize(
    ("host", "tenant", "site"),
    [
        ("ncr.wd1.myworkdayjobs.com", "ncr", "ext_us"),
        ("hitachi.wd1.myworkdayjobs.com", "hitachi", "hitachi"),
        ("taylor.wd1.myworkdayjobs.com", "taylor", "external"),
    ],
)
def test_over_budget_non_hpe_throttle_leaves_partial_result_and_stops_requests(
    monkeypatch, retry_after, host, tenant, site
) -> None:
    config = WorkdayTargetConfig(host=host, tenant=tenant, site=site)
    target = SourceTarget(board_id=config.board_id, company=tenant, workday=config)
    paths = [f"/job/Remote/Software-Engineer_R{i}" for i in range(8)]
    calls, waits = [], []
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def handler(request):
        path = "/job/" + request.url.path.partition("/job/")[2]
        calls.append(path)
        if path == paths[0]:
            payload = detail(path)
            payload["jobPostingInfo"]["externalUrl"] = f"https://{config.host}/{site}{path}"
            return httpx.Response(200, json=payload)
        return httpx.Response(429, headers={"Retry-After": retry_after})

    collector = WorkdayCollector(
        httpx.Client(transport=httpx.MockTransport(handler)), delay=0, detail_concurrency=4
    )
    result = collector.hydrate_paths(target, paths)
    assert calls == paths[:2]
    assert waits == [1.0]
    assert result.status is CollectionStatus.PARTIAL
    assert [job.source_job_id for job in result.jobs] == ["R0"]
    assert collector.last_counts["rate_limit_deferred_details"] == 6
    assert collector.last_counts["paced_workday_detail_retry_budget_exhausted"] is True

def test_new_detail_throttle_scope_does_not_pace_unobserved_or_listing_only_boards() -> None:
    for host, tenant, site in [
        ("destinationpet.wd1.myworkdayjobs.com", "destinationpet", "external"),
        ("alto.wd1.myworkdayjobs.com", "alto", "FuzeHealthCareerSite"),
        ("abbott.wd5.myworkdayjobs.com", "abbott", "another_career_site"),
    ]:
        config = WorkdayTargetConfig(host=host, tenant=tenant, site=site)
        assert WorkdayCollector._detail_pacing(config.board_id) is None


@pytest.mark.parametrize("external", [
    "https://acme.wd1.myworkdayjobs.com/External",
    "https://acme.wd1.myworkdayjobs.com/External/job/Austin/Different_R-78",
    "https://acme.wd1.myworkdayjobs.com/Other/job/Austin/Engineer_R-77",
    "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/job/Austin/Engineer_R-77",
    "https://other.wd1.myworkdayjobs.com/External/job/Austin/Engineer_R-77",
    "https://acme.wd1.myworkdayjobs.com/External/job/Austin%2FEngineer_R-77",
])
def test_detail_rejects_nonvacancy_or_unbound_external_link(external):
    path = "/job/Austin/Engineer_R-77"
    payload = detail(path)
    payload["jobPostingInfo"]["externalUrl"] = external
    with client_for_pages({}, {path: payload}) as client:
        result = WorkdayCollector(client, delay=0).hydrate_paths(TARGET, [path])
    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs == []


def test_ordinary_index_hydration_stops_unpaced_target_at_first_429(monkeypatch):
    calls = []
    monkeypatch.setattr(workday.time, "sleep", lambda _: None)
    first, second = "/job/Remote/Engineer_R1", "/job/Remote/Engineer_R2"

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json=detail(request.url.path.split(CONFIG.site, 1)[-1]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        collector = WorkdayCollector(http, delay=0, detail_concurrency=4,
                                      defer_unpaced_hydration_on_429=True)
        outcome = collector.hydrate_paths(TARGET, [first, second])
        assert outcome.status is CollectionStatus.PARTIAL
        assert not outcome.jobs and len(calls) == 1
        assert collector.last_counts["detail_attempts"] == 1
        assert collector.last_counts["rate_limit_deferred_details"] == 1
        assert "HTTP 429" in outcome.errors[0]
        healthy = collector.hydrate_paths(TARGET, [first, second])
        assert healthy.status is CollectionStatus.SUCCESS and len(healthy.jobs) == 2
        assert len(calls) == 3
        assert "rate_limit_deferred_details" not in collector.last_counts


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("jobReqId", None, "missing_requisition_id"),
        ("title", "", "missing_title"),
        ("externalPath", "/job/other/R2", "external_path_mismatch"),
        ("externalUrl", "https://other.wd1.myworkdayjobs.com/External/job/Remote/Engineer_R1", "external_url_mismatch"),
        ("posted", "true", "malformed_posted_status"),
    ],
)
def test_hydration_value_errors_have_bounded_rejection_counts(field, value, reason):
    path = "/job/Remote/Engineer_R1"
    body = detail(path)
    body["jobPostingInfo"][field] = value
    with client_for_pages({}, {path: body}) as client:
        collector = WorkdayCollector(client, delay=0)
        result = collector.hydrate_paths(TARGET, [path])
    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs == []
    assert result.errors == [f"detail {path}: ValueError"]
    assert collector.last_counts["detail_attempts"] == 1
    assert collector.last_counts["quarantined"] == 1
    assert {k: v for k, v in collector.last_counts.items() if k.startswith("detail_rejected_")} == {
        f"detail_rejected_{reason}": 1
    }


def test_distinct_failed_details_count_once_and_omit_unknown_exception_text(monkeypatch):
    paths = ["/job/Remote/Engineer_R1", "/job/Remote/Engineer_R2"]
    with client_for_pages({}, {path: detail(path) for path in paths}) as client:
        collector = WorkdayCollector(client, delay=0, detail_concurrency=2)

        def unknown_value_error(*args):
            raise ValueError("untrusted body content must never appear in telemetry")

        monkeypatch.setattr(collector, "_normalize", unknown_value_error)
        result = collector.hydrate_paths(TARGET, paths)
    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs == []
    assert result.errors == [f"detail {path}: ValueError" for path in paths]
    assert collector.last_counts["detail_attempts"] == 2
    assert collector.last_counts["quarantined"] == 2
    assert collector.last_counts["detail_rejected_other_value_error"] == 2
    assert "untrusted" not in str(collector.last_counts)
