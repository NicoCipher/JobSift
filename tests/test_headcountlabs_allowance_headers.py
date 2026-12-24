"""Official monthly Limit/Remaining pair: infer a conservative usage floor only."""
from datetime import UTC, datetime

import httpx
import pytest

from job_scout.headcountlabs import MONTHLY_RECORD_CAP, HeadcountLabsDiscovery
from job_scout.headcountlabs_verify import run_live_job_level_check
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

NOW = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize("path", ["normal", "manual"])
@pytest.mark.parametrize(("prior", "headers", "expected"), [
    (89975, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "10001"}, 1),
    (89975, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "10000"}, 0),
    (89999, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "100000"}, 1),
    (89975, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "100001"}, 25),
    (89975, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "bad"}, 25),
    (89975, {"X-Data-Records-Limit": "bad", "X-Data-Records-Remaining": "10001"}, 25),
    (89975, {"X-Data-Records-Remaining": "10001"}, 25),
    (89975, {"X-Data-Records-Limit": "110000", "X-Data-Records-Remaining": "10001"}, 25),
    # Existing stricter reserve/used behavior remains authoritative.
    (89975, {"X-Data-Records-Remaining": "10000"}, 0),
    (89975, {"X-Data-Records-Limit": "90000", "X-Data-Records-Remaining": "2"}, 2),
    (89975, {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "100", "X-Data-Records-Used": "90001"}, 0),
])
def test_pair_bounds_next_list_in_existing_paths(tmp_path, path, prior, headers, expected):
    requested = []

    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": prior}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 25}, headers=headers)
        assert request.url.path == "/v1/jobs"
        count = int(request.url.params["limit"])
        requested.append(count)
        return httpx.Response(200, json={"data": [], "next_cursor": None},
                              headers={"X-Data-Records-Charged": str(count)})

    with httpx.Client(transport=httpx.MockTransport(hcl)) as client:
        if path == "normal":
            store = SourceDiscoveryStore(create_repository(tmp_path / "local.sqlite3"))
            result = HeadcountLabsDiscovery(
                client, store, api_key="fixture_only", enabled=True, delay_seconds=0,
                max_records_per_run=25, allow_unconfigured_europe=False,
            ).discover(base_target_identities=set(), observed_at=NOW)
            assert result["records_consumed"] == expected
        else:
            with httpx.Client(transport=httpx.MockTransport(
                lambda _: pytest.fail("unexpected employer request")
            )) as ats:
                result = run_live_job_level_check(api_key="fixture_only", now=NOW,
                                                  hcl_client=client, ats_client=ats)
            assert result["api_records_consumed"] == expected
    assert requested == ([expected] if expected else [])


def test_returned_pair_reports_shared_jump_separately_from_charge():
    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": MONTHLY_RECORD_CAP - 1}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 100})
        assert request.url.params["limit"] == "1"
        return httpx.Response(200, json={"data": []}, headers={
            "X-Data-Records-Charged": "1", "X-Data-Records-Limit": "100000",
            "X-Data-Records-Remaining": "9990",
        })

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as client,
        httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected employer request"))) as ats,
    ):
        report = run_live_job_level_check(api_key="fixture_only", now=NOW, hcl_client=client, ats_client=ats)
    assert report["api_records_consumed"] == 1
    assert report["monthly_records_used"] == MONTHLY_RECORD_CAP + 10
    assert report["stop_reason"] is None
