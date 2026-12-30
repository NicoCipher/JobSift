"""Offline transport replays. No inventory or publisher is opened."""

from datetime import UTC, datetime

import httpx
import pytest

from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.models import CollectionStatus, SourceTarget

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)


def replay(statuses, *, count=1, budget=8, board_status=200, headers=None):
    calls = []
    rows = [
        {
            "shortcode": f"ABCDEF{i:04d}",
            "title": "Software Engineer",
            "created_at": "2026-12-12",
            "published_on": "2026-12-12",
        }
        for i in range(count)
    ]

    def serve(request):
        if "/api/v1/" in request.url.path:
            return httpx.Response(board_status, json={"jobs": rows})
        code = request.url.path.split("/")[-1]
        status = statuses[len(calls)]
        calls.append(code)
        return httpx.Response(
            status,
            headers=headers,
            json={
                "shortcode": code,
                "title": rows[0]["title"],
                "state": "published",
                "isInternal": False,
                "published": "2026-12-12T00:00:00Z",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        collector = WorkableCollector(client, detail_budget=budget, clock=lambda: NOW)
        result = collector.collect(SourceTarget(board_id="flosum", company="Flosum"))
    return result, calls


@pytest.mark.parametrize("status", [502, 504])
def test_spare_request_can_complete_a_board(status):
    result, calls = replay([status, 200, 200], count=2)
    assert result.status == CollectionStatus.SUCCESS
    assert len(result.jobs) == 2 and all(job.posted_at for job in result.jobs)
    assert calls == ["ABCDEF0000", "ABCDEF0000", "ABCDEF0001"]


def test_first_attempts_take_priority_and_retry_is_bounded():
    result, calls = replay([502, 200], count=2, budget=2)
    assert result.status == CollectionStatus.PARTIAL
    assert calls == ["ABCDEF0000", "ABCDEF0001"]
    result, calls = replay([502, 502])
    assert result.status == CollectionStatus.PARTIAL
    assert len(calls) == 2 and result.jobs[0].posted_at is None


@pytest.mark.parametrize("status", [403, 429, 503, 502])
def test_stop_on_throttle_or_retry_after(status):
    headers = {"Retry-After": "60"} if status >= 500 else {}
    result, calls = replay([status, 200], count=2, headers=headers)
    assert result.status == CollectionStatus.PARTIAL
    assert len(calls) == 1


def test_partial_http_body_cannot_prove_absence_or_publication():
    result, calls = replay([], board_status=206, count=0)
    assert result.status != CollectionStatus.SUCCESS and not calls
    result, _ = replay([206])
    assert result.status == CollectionStatus.PARTIAL
    assert result.jobs[0].posted_at is None and result.jobs[0].apply_url is None
