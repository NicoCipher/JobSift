from datetime import UTC, datetime

import httpx
import pytest
from test_incremental_collection import greenhouse_job, target

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.domain.models import CollectionStatus
from job_scout.incremental_collection import IncrementalTargetState

KEY = "greenhouse_detail_application_deadline"
DETAIL = "2026-12-14T14:15:00-05:00"
POSTED = "2026-12-14T05:30:00Z"


def collect(
    *,
    value=DETAIL,
    enable=True,
    status=200,
    detail_id=1,
    with_list_date=False,
    redirect=False,
):
    calls = []

    def provider(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/boards/acme/jobs":
            item = greenhouse_job(1, first_published=POSTED if with_list_date else None)
            # Same-named field on an index row is not exact-detail evidence.
            return httpx.Response(200, json={"jobs": [{**item, "application_deadline": DETAIL}]})
        if request.url.path == "/v1/boards/acme/jobs/1" and redirect:
            return httpx.Response(302, headers={"Location": "/v1/boards/other/jobs/1"})
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={
            **greenhouse_job(1, first_published=POSTED),
            "id": detail_id,
            "application_deadline": value,
        })

    with httpx.Client(
        transport=httpx.MockTransport(provider), follow_redirects=redirect
    ) as client:
        collector = GreenhouseCollector(
            client,
            incremental_states=[IncrementalTargetState(source="greenhouse", board_id="acme")],
            capture_detail_deadline=enable,
        )
        return collector.collect(target()), calls


def test_exact_detail_adds_deadline_without_another_request_or_changing_original_date():
    enabled, calls = collect()
    default, default_calls = collect(enable=False)
    assert enabled.status == default.status == CollectionStatus.SUCCESS
    assert calls == default_calls == ["/v1/boards/acme/jobs", "/v1/boards/acme/jobs/1"]
    job = enabled.jobs[0]
    assert job.posted_at == default.jobs[0].posted_at == datetime(2026, 12, 14, 5, 30, tzinfo=UTC)
    assert job.raw_metadata[KEY] == {
        "board": "acme",
        "post_id": "1",
        "deadline_utc": "2026-12-14T19:15:00+00:00",
    }
    assert KEY not in default.jobs[0].raw_metadata
    assert {k: v for k, v in job.raw_metadata.items() if k != KEY} == default.jobs[0].raw_metadata
    exclude = {"raw_metadata", "last_seen_at", "discovered_at"}
    assert job.model_dump(exclude=exclude) == default.jobs[0].model_dump(exclude=exclude)


@pytest.mark.parametrize("value", [
    None, 1797220000, True, {}, "", "2026-12-14", "2026-12-14T07:00:00",
    "2026-12-14T07:00:00-00:00", "2026-12-14T07:00:00+05:60",
    "2026-02-30T07:00:00Z", "0001-01-01T00:00:00+01:00",
])
def test_missing_or_invalid_deadline_does_not_add_evidence_or_lose_the_job(value):
    observed, calls = collect(value=value)
    assert len(calls) == 2
    assert observed.status == CollectionStatus.SUCCESS
    assert KEY not in observed.jobs[0].raw_metadata
    assert observed.jobs[0].posted_at is not None


def test_list_response_with_a_date_does_not_force_detail_or_supply_deadline():
    result, calls = collect(with_list_date=True)
    assert calls == ["/v1/boards/acme/jobs"]
    assert KEY not in result.jobs[0].raw_metadata


@pytest.mark.parametrize("options", [
    {"status": 429}, {"status": 404}, {"detail_id": 2}, {"detail_id": "1"}, {"redirect": True},
])
def test_nonexact_or_failed_response_supplies_no_deadline_evidence(options):
    result, _ = collect(**options)
    assert all(KEY not in job.raw_metadata for job in result.jobs)


@pytest.mark.parametrize(("deadline", "original", "status", "freshness"), [
    ("2026-12-14T14:14:59-05:00", POSTED, "closed_at_employer", None),
    (DETAIL, POSTED, "closed_at_employer", None),
    ("2026-12-14T19:15:01Z", POSTED, "verified", "fresh_72h"),
    ("2026-12-14T19:15:01Z", None, "verified", "unknown_posting_age"),
    ("2026-12-14T19:15:01Z", "2026-12-11T19:14:59Z", "verified", "stale_over_72h"),
    ("absent", POSTED, "verified", "fresh_72h"),
    (None, POSTED, "verified", "fresh_72h"),
    ("2026-12-14T19:15:00", POSTED, "malformed_response", None),
])
def test_indexed_exact_detail_holds_elapsed_deadline_without_extra_requests(
    deadline, original, status, freshness,
):
    from job_scout.exact_core_posting import (
        DiscoveryOrigin,
        ExactPostingRequest,
        observe_exact_core_posting,
    )

    now = datetime(2026, 12, 14, 19, 15, tzinfo=UTC)
    payload = greenhouse_job(1, first_published=original)
    if deadline != "absent":
        payload["application_deadline"] = deadline
    calls = []

    def respond(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = observe_exact_core_posting(
            ExactPostingRequest({"source": "greenhouse", "coordinates": {"board": "acme"}},
                                "Acme", "1", None),
            origin=DiscoveryOrigin("fixture", "one", {"application_deadline": "2025-01-01T00:00:00Z"}),
            client=client, now=now,
        )
    assert calls == [("GET", "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1")]
    assert result.employer_requests == 1
    assert (result.status, result.freshness_status) == (status, freshness)
    if status == "verified":
        assert result.job is not None and result.job.apply_url is None
        assert KEY not in result.job.raw_metadata
    else:
        assert result.job is None
