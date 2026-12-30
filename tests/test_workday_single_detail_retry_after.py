"""Workday terminal detail retries, with mock transport only."""
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from job_scout.collectors import workday
from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import load_production_registry
from job_scout.shard_fanin import _validate_invalidation_coverage

ICF = "icf.wd5.myworkdayjobs.com:icf:icfexternal_career_site"
UCHICAGO = "uchicago.wd5.myworkdayjobs.com:uchicago:external"
ALTO = "alto.wd1.myworkdayjobs.com:alto:Alto_External_Career_Site"
REGISTRY = Path("config/source_registries/production_active_v1.json")
PATH = "/job/Engineer_SYNTHETIC"


def run(monkeypatch, board, hints, *, success_attempt=None, full=False, paths=1):
    registry = load_production_registry(REGISTRY)
    target = next(t for t in registry.targets if t.source_target().board_id == board)
    source = target.source_target()
    calls, waits = [], []
    monkeypatch.setattr(workday.time, "sleep", waits.append)
    detail_paths = [PATH] if paths == 1 else [PATH, PATH + "2"]

    def respond(request):
        assert request.url.host == source.workday.host
        if request.method == "POST":
            assert full
            return httpx.Response(200, json={"total": 1, "jobPostings": [{"externalPath": PATH}]})
        assert request.method == "GET"
        assert any(request.url.path.endswith(path) for path in detail_paths)
        calls.append(request.url.path)
        if len(calls) == success_attempt:
            return httpx.Response(200, json={"jobPostingInfo": {
                "jobReqId": "SYNTHETIC", "title": "Engineer", "externalUrl": f"https://{source.workday.host}/{source.workday.site}"
                + next(path for path in detail_paths if request.url.path.endswith(path)),
            }})
        header = hints[min(len(calls) - 1, len(hints) - 1)]
        return httpx.Response(429, headers={} if header is None else {"Retry-After": header})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        collector = workday.WorkdayCollector(client, delay=0.5)
        outcome = collector.collect(source) if full else collector.hydrate_paths(source, detail_paths)
    if outcome.status is not CollectionStatus.SUCCESS:
        with pytest.raises(ValueError, match="requires successful authoritative target collection"):
            _validate_invalidation_coverage(
                registry=registry,
                artifacts=[SimpleNamespace(targets=[SimpleNamespace(
                    target_identity=target.target_identity, status=outcome.status, source="workday",
                )])],
                invalidated_identities=[("workday", board, "synthetic-retained")],
            )
    return outcome.status, calls, waits


@pytest.mark.parametrize("board", [ICF, UCHICAGO])
@pytest.mark.parametrize("hint", ["60", "Fri, 01 Jan 2100 00:00:00 GMT"])
def test_long_valid_hint_defers_without_retry(monkeypatch, board, hint):
    status, calls, waits = run(monkeypatch, board, [hint])
    assert status is CollectionStatus.PARTIAL
    assert len(calls) == 1 and waits == [0.5]


@pytest.mark.parametrize("board", [ICF, UCHICAGO])
def test_short_valid_hint_retries_same_path(monkeypatch, board):
    status, calls, waits = run(monkeypatch, board, ["2"], success_attempt=2)
    assert status is CollectionStatus.SUCCESS
    assert len(calls) == 2 and len(set(calls)) == 1 and waits == [2.0, 0.5]


@pytest.mark.parametrize("hints,expected_wait", [
    (["35", "35"], [35.0, 0.5]),
    (["40", None], [40.0, 0.5]),
    ([None, "40"], [0.5, 0.5]),
])
def test_mixed_retries_cannot_exceed_wait_budget(monkeypatch, hints, expected_wait):
    status, calls, waits = run(monkeypatch, ICF, hints)
    assert status is CollectionStatus.PARTIAL
    assert len(calls) == 2 and len(set(calls)) == 1 and waits == expected_wait


@pytest.mark.parametrize("hint", [None, "garbage", "0", "-1", "Fri, 01 Jan 2100 00:00:00"])
def test_missing_or_malformed_hints_keep_normal_retry(monkeypatch, hint):
    status, calls, waits = run(monkeypatch, ICF, [hint])
    assert status is CollectionStatus.PARTIAL
    assert len(calls) == 3 and len(set(calls)) == 1 and waits == [0.5, 0.5, 0.5]


@pytest.mark.parametrize(("board", "full", "paths", "count"), [
    (ALTO, False, 1, 3),
    (ICF, True, 1, 3),
    (UCHICAGO, False, 2, 6),
])
def test_does_not_change_other_boards_full_collection_or_multiple_paths(
    monkeypatch, board, full, paths, count,
):
    status, calls, _ = run(monkeypatch, board, ["60"], full=full, paths=paths)
    assert status is CollectionStatus.PARTIAL
    assert len(calls) == count


def test_healthy_single_detail_needs_no_retry(monkeypatch):
    status, calls, waits = run(monkeypatch, UCHICAGO, [None], success_attempt=1)
    assert status is CollectionStatus.SUCCESS
    assert len(calls) == 1 and waits == [0.5]


@pytest.mark.parametrize(("hint", "failure", "expected_attempts", "ending"), [
    ("40", "timeout", 2, "network ReadTimeout: synthetic"),
    ("2", "503", 3, "HTTP 503"),
])
def test_valid_hint_keeps_429_after_later_transient_error(
    monkeypatch, hint, failure, expected_attempts, ending,
):
    registry = load_production_registry(REGISTRY)
    target = next(t.source_target() for t in registry.targets if t.source_target().board_id == ICF)
    calls, waits = [], []
    monkeypatch.setattr(workday.time, "sleep", waits.append)

    def respond(request):
        assert request.method == "GET" and request.url.path.endswith(PATH)
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": hint})
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        outcome = workday.WorkdayCollector(http).hydrate_paths(target, [PATH])
    assert outcome.status is CollectionStatus.PARTIAL and not outcome.jobs
    assert len(calls) == expected_attempts and len(set(calls)) == 1
    assert sum(waits[:-1]) <= workday.PACED_DETAIL_RETRY_BUDGET_SECONDS
    assert outcome.errors == [f"detail {PATH}: HTTP 429 followed by {ending}"]
