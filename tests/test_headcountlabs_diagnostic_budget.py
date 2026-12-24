"""No-network regressions for the disposable Headcount diagnostic quota."""
from datetime import UTC, datetime

import httpx
import pytest

from job_scout.headcountlabs import MONTHLY_RECORD_CAP
from job_scout.headcountlabs_verify import run_live_job_level_check

NOW = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize("remaining", [0, 1])
def test_count_refreshes_monthly_capacity_before_job_records(remaining):
    calls = []

    def hcl(request):
        calls.append((request.url.path, request.url.params.get("limit")))
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": MONTHLY_RECORD_CAP - 25}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 100}, headers={
                "X-Data-Records-Used": str(MONTHLY_RECORD_CAP - remaining),
            })
        assert request.url.path == "/v1/jobs"
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json={"data": []}, headers={"X-Data-Records-Charged": str(limit)})

    def ats(_request):
        pytest.fail("no source leads should reach the employer transport")

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(ats)) as ats_client,
    ):
        report = run_live_job_level_check(
            api_key="fixture_only", now=NOW, max_records=25,
            hcl_client=client, ats_client=ats_client,
        )
    expected = [("/v1/usage/analytics", None), ("/v1/jobs/count", None)]
    if remaining:
        expected.append(("/v1/jobs", "1"))
    assert calls == expected
    assert report["api_records_consumed"] == remaining
    assert report["monthly_records_used"] == MONTHLY_RECORD_CAP
    assert report["production_writes"] is False
    assert report["employer_requests_sent"] == 0
    if remaining == 0:
        assert report["status"] == "stopped"
        assert report["stop_reason"] == "quota_exhausted"


@pytest.mark.parametrize("charged,returned", [(2, 0), (1, 2)])
def test_provider_overrun_is_reported_without_routing_leads(charged, returned):
    calls = []

    def hcl(request):
        calls.append((request.url.path, request.url.params.get("limit")))
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": MONTHLY_RECORD_CAP - 1}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 100})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [{"job_id": str(i)} for i in range(returned)]},
                              headers={"X-Data-Records-Charged": str(charged)})

    def ats(_request):
        pytest.fail("overrun must not route any indexed leads")

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(ats)) as ats_client,
    ):
        report = run_live_job_level_check(
            api_key="fixture_only", now=NOW, max_records=25,
            hcl_client=client, ats_client=ats_client,
        )
    assert calls[-1] == ("/v1/jobs", "1")
    assert report["api_records_consumed"] == charged
    assert report["raw_indexed_leads"] == 0
    assert report["stop_reason"] == "malformed_response"
    assert report["production_writes"] is False


@pytest.mark.parametrize("count_headers", [{}, {"X-Data-Records-Used": "invalid"}])
def test_missing_or_malformed_count_usage_retains_last_known_floor(count_headers):
    requested = []

    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": MONTHLY_RECORD_CAP - 2}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 100}, headers=count_headers)
        requested.append(int(request.url.params["limit"]))
        return httpx.Response(200, json={"data": []}, headers={"X-Data-Records-Charged": "2"})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected employer request"))) as ats,
    ):
        report = run_live_job_level_check(api_key="fixture_only", now=NOW, hcl_client=client, ats_client=ats)
    assert requested == [2]
    assert report["api_records_consumed"] == 2
    assert report["monthly_records_used"] == MONTHLY_RECORD_CAP


def test_unavailable_preflight_stops_before_count_or_list():
    paths = []

    def hcl(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"data": [{"returned_records": "unknown"}]})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected employer request"))) as ats,
    ):
        report = run_live_job_level_check(api_key="fixture_only", now=NOW, hcl_client=client, ats_client=ats)
    assert paths == ["/v1/usage/analytics"]
    assert report["reason"] == "usage_unavailable"
    assert report["api_records_consumed"] == 0


def test_provider_shared_usage_jump_is_not_request_overcharge():
    requested = []

    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": MONTHLY_RECORD_CAP - 1}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 100})
        requested.append(int(request.url.params["limit"]))
        return httpx.Response(200, json={"data": []}, headers={
            "X-Data-Records-Charged": "1", "X-Data-Records-Used": str(MONTHLY_RECORD_CAP + 10),
        })

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected employer request"))) as ats,
    ):
        report = run_live_job_level_check(api_key="fixture_only", now=NOW, hcl_client=client, ats_client=ats)
    assert requested == [1]
    assert report["api_records_consumed"] == 1
    assert report["monthly_records_used"] == MONTHLY_RECORD_CAP + 10
    assert report["stop_reason"] is None


def test_count_daily_quota_exhausted_stops_before_job_list():
    paths = []

    def hcl(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": 0}]})
        return httpx.Response(200, json={"count": 100}, headers={"X-Data-Requests-Remaining": "0"})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected employer request"))) as ats,
    ):
        report = run_live_job_level_check(api_key="fixture_only", now=NOW, hcl_client=client, ats_client=ats)
    assert paths == ["/v1/usage/analytics", "/v1/jobs/count"]
    assert report["stop_reason"] == "daily_request_cap"
    assert report["api_records_consumed"] == 0
