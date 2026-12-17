from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from job_scout import inventory_refresh
from job_scout import priority_greenhouse as priority
from job_scout.incremental_collection import IncrementalTargetState
from job_scout.production_registry import ProductionTarget
from job_scout.yield_scheduling import TargetYieldSignal

NOW = datetime(2026, 12, 17, tzinfo=UTC)


def target(board):
    return ProductionTarget(source="greenhouse", target_identity=f"greenhouse:{board}",
                            coordinates={"board": board}, company_hint=board)


def registry(boards):
    base = inventory_refresh.load_production_registry(
        Path("config/source_registries/production_active_v1.json")
    )
    return base.model_copy(update={"targets": [target(b) for b in sorted(boards)],
                                   "target_counts_by_source": {"greenhouse": len(boards)}})


def row(board, age, status="invalid_target"):
    completed = NOW - timedelta(hours=age)
    return {"target_identity": f"greenhouse:{board}", "source": "greenhouse",
            "started_at": (completed - timedelta(seconds=5)).isoformat(),
            "completed_at": completed.isoformat(), "status": status, "raw_postings_received": 0,
            "normalized_jobs": 0, "run_status": "success",
            "run_started_at": (completed - timedelta(minutes=1)).isoformat(),
            "run_completed_at": (completed + timedelta(seconds=5)).isoformat()}


class Repo:
    def connect(self):
        from contextlib import nullcontext
        return nullcontext(None)


@pytest.fixture
def setup(monkeypatch):
    parent = registry([*priority.PRIORITY, *priority.DONORS, "rapidsos", "kalepa", "other"])
    ordinary = registry([*priority.DONORS, "other"])
    selection = {t.target_identity: {"last_observed_at": None, "first_discovered_at": None}
                 for t in parent.targets}
    rows = [row(board, age) for board in priority.DONORS for age in (2, 6, 10)]
    monkeypatch.setattr(priority, "_read_history",
                        lambda con, ids: [r for r in rows if r["target_identity"] in ids])
    return parent, ordinary, selection, rows


def swap(setup, signals=None):
    parent, ordinary, selection, _ = setup
    return priority.prioritize(Repo(), parent, ordinary, signals or {}, selection, now=NOW)


def test_two_slots_no_new_admission(setup):
    parent, ordinary, _, _ = setup
    result, swaps = swap(setup)
    assert swaps == {"reddit": "cocoon", "impiricus": "coverahealth"}
    assert result.target_counts_by_source == ordinary.target_counts_by_source
    assert len(result.targets) == len(ordinary.targets)
    assert {t.target_identity for t in result.targets} <= {t.target_identity for t in parent.targets}
    assert {t.target_identity for t in result.targets} == {
        "greenhouse:reddit", "greenhouse:impiricus", "greenhouse:cycles",
        "greenhouse:dnsfilter", "greenhouse:other",
    }


def test_recent_failure_blocks_priority(setup):
    setup[3].append(row("reddit", 1, "rate_limited"))
    assert swap(setup)[1] == {"impiricus": "cocoon"}


def test_recent_success_and_other_reclaim(setup):
    setup[2]["greenhouse:reddit"]["last_observed_at"] = (NOW-timedelta(hours=2)).isoformat()
    assert swap(setup)[1] == {"impiricus": "cocoon"}
    setup[2]["greenhouse:cocoon"]["repeat_invalid_deferred"] = "yes"
    assert swap(setup)[1] == {}


def test_donor_positive_yield_and_recent_recovery(setup):
    setup[3].append(row("cocoon", 1, "success"))
    signal = TargetYieldSignal(target_identity="greenhouse:coverahealth",
                               source="greenhouse", observations=1, fresh_jobs=1,
                               eligible_fresh_jobs=1, eligible_observations=1)
    assert swap(setup, {"greenhouse:coverahealth": signal})[1] == {
        "reddit": "cycles", "impiricus": "dnsfilter",
    }


def test_already_selected_and_missing_admission(setup):
    parent, _, selection, rows = setup
    ordinary = registry(["reddit", "cocoon"])
    assert swap((parent, ordinary, selection, rows))[1] == {"impiricus": "cocoon"}
    parent = registry(["reddit", *priority.DONORS])
    assert swap((parent, ordinary, selection, rows))[1] == {}


@pytest.mark.parametrize("bad", ["not-a-date", "2026-12-17T00:00:00", "2026-12-18T00:00:00Z"])
def test_unknown_date_fails_closed(setup, bad):
    invalid = row("reddit", 30)
    invalid["completed_at"] = bad
    setup[3].append(invalid)
    assert swap(setup)[1] == {"impiricus": "cocoon"}


def test_history_cap_unavailable(setup, monkeypatch):
    monkeypatch.setattr(priority, "_read_history", lambda *a: None)
    assert swap(setup)[1] == {}


def test_history_read_error_preserves_ordinary_plan(setup, monkeypatch, capsys):
    def unavailable(*args):
        raise RuntimeError("private backend error")

    monkeypatch.setattr(priority, "_read_history", unavailable)
    result, swaps = swap(setup)
    assert result is setup[1]
    assert swaps == {}
    output = capsys.readouterr().out
    assert "RuntimeError" in output
    assert "private backend error" not in output


def test_planner_manifest_and_list_only(setup, monkeypatch):
    parent, _, selection, _ = setup
    for board in ["reddit", "impiricus", "rapidsos", "kalepa"]:
        selection[f"greenhouse:{board}"]["first_discovered_at"] = NOW.isoformat()
    # Never-checked new admissions are due; the ordinary fairness order selects older donors.
    states = [IncrementalTargetState(source="greenhouse", board_id=t.coordinates["board"])
              for t in parent.targets]
    kwargs = {
        "registry": parent, "cohort": 0, "limits": {"greenhouse": 5},
        "selection_state": selection, "yield_state": {}, "yield_extra_budget": 0,
        "incremental_target_state": states,
    }
    original = priority.prioritize
    monkeypatch.setattr(priority, "prioritize", lambda *a: original(*a, now=NOW))
    base, _, bm = inventory_refresh.build_refresh_plan(**kwargs)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(**kwargs, priority_repository=Repo())
    assert base.total_targets == plan.total_targets == 5
    assert base.total_shards == plan.total_shards == len(bm.shards) == len(manifest.shards)
    assert plan.priority_greenhouse_swaps == {"reddit": "cocoon", "impiricus": "coverahealth"}
    assert plan.priority_greenhouse_tracked == list(priority.PRIORITY)
    collector = inventory_refresh._refresh_collector_factory(
        "greenhouse", workday_detail_concurrency=1, registry=subset, workday_briefs=None,
        workday_retained_candidates=None, incremental_target_state=plan.incremental_target_state,
        manual_greenhouse_boards=plan.priority_greenhouse_swaps,
    )
    assert collector.list_only_boards == {"reddit", "impiricus"}


def job(id, *, first=NOW-timedelta(hours=12), source_id="123", board="reddit",
        fingerprint="a"):
    return NS(id=id, source_job_id=source_id, source_board_id=board, source="greenhouse",
              posted_at=first, raw_metadata={"first_published": first.isoformat() if first else None},
              canonical_url=f"https://job-boards.greenhouse.io/{board}/jobs/{source_id}",
              content_fingerprint=fingerprint)


@pytest.mark.parametrize("fan_status", ["success", "partial"])
def test_attribution_excludes_known_missing_expired_edited_and_replayed(fan_status):
    plan = NS(priority_greenhouse_swaps={"reddit": "cocoon"},
              priority_greenhouse_tracked=["reddit", "impiricus"],
              incremental_target_state=[IncrementalTargetState(
                  source="greenhouse", board_id="reddit", known_source_job_ids=["111"]),
                  IncrementalTargetState(source="greenhouse", board_id="impiricus")])
    good = job("good")
    old = job("old", source_id="111")
    missing = job("missing", first=None)
    stale = job("stale", first=NOW-timedelta(hours=73))
    edited = job("edited", source_id="124")
    status = NS(persisted_at=NOW, replayed=False, status=fan_status,
                local_authorization_holds=0)
    artifacts = [NS(targets=[NS(target_identity="greenhouse:reddit", source="greenhouse",
                                status="success", jobs=[good, old, missing, stale, edited])])]
    evidence = priority.observation_evidence(plan, status, artifacts)
    assert set(evidence["jobs"]) == {"good", "edited"}
    batch = NS(status="delivered", assembled_at=NOW+timedelta(minutes=2),
               delivered_at=NOW+timedelta(minutes=3),
               items=[NS(representative_job_id=k) for k in ["good", "old", "edited"]])
    snapshot = NS(evaluated_at=NOW+timedelta(minutes=1),
                  jobs=[good, old, job("edited", source_id="124", fingerprint="b")])
    assert priority.confirmed_new(evidence, status, batch, "released", snapshot) == {
        "reddit": 1, "impiricus": 0,
    }
    assert priority.confirmed_new(evidence, status, batch, "recovered_release", snapshot) == {
        "reddit": 0, "impiricus": 0,
    }
    batch.delivered_at = NOW+timedelta(hours=61)
    assert priority.confirmed_new(evidence, status, batch, "released", snapshot)["reddit"] == 0
    # An incomplete priority board or authorization hold must not supply proof.
    artifacts[0].targets[0].status = "partial"
    assert priority.observation_evidence(plan, status, artifacts)["jobs"] == {}
    artifacts[0].targets[0].status = "success"
    status.local_authorization_holds = 1
    assert priority.observation_evidence(plan, status, artifacts)["jobs"] == {}
    assert priority.confirmed_new(evidence, status, batch, "released", snapshot)["reddit"] == 0
    status.local_authorization_holds = 0
    status.replayed = True
    assert priority.observation_evidence(plan, status, artifacts)["jobs"] == {}


@pytest.mark.parametrize("code", [200, 206, 302, 404, 429, 503])
def test_replacement_listing_attempt_limit(monkeypatch, code):
    import httpx

    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.domain.models import SourceTarget

    requests = []
    def respond(request):
        requests.append(str(request.url))
        if code != 200:
            return httpx.Response(code, headers={"Location": "https://example.com/redirect"})
        return httpx.Response(200, json={"jobs": [
            {"id": 101, "title": "Software Engineer", "content": "<p>Build software.</p>",
             "absolute_url": "https://job-boards.greenhouse.io/reddit/jobs/101",
             "first_published": "2026-12-16T01:00:00Z", "location": {"name": "Remote, US"}},
            {"id": 102, "title": "Software Engineer", "content": "<p>Build software.</p>",
             "absolute_url": "https://job-boards.greenhouse.io/reddit/jobs/102"},
        ]})
    actual_client = httpx.Client
    collector = GreenhouseCollector(
        client=actual_client(transport=httpx.MockTransport(respond)),
        incremental_states=[IncrementalTargetState(source="greenhouse", board_id="reddit")],
    )
    collector.list_only_boards = frozenset({"reddit"})

    def mock_client(**kwargs):
        # The actual constructor defaults to no redirects. Preserve those flags.
        assert isinstance(kwargs.pop("transport"), httpx.HTTPTransport)
        return actual_client(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(httpx, "Client", mock_client)
    result = collector.collect(SourceTarget(board_id="reddit", company="Reddit"))
    assert len(requests) == 1
    assert requests[0].endswith("/boards/reddit/jobs?content=true")
    assert collector.last_counts["detail_requests"] == 0
    if code == 200:
        assert [j.source_job_id for j in result.jobs] == ["101"]
    else:
        assert not result.jobs


def test_postgres_history_cap():
    import os
    url = os.getenv("JOBSIFT_TEST_POSTGRES_URL")
    if url != "postgresql://postgres:postgres@127.0.0.1:5432/postgres":
        pytest.skip("disposable local CI PostgreSQL only")
    import psycopg
    from psycopg.rows import dict_row

    from job_scout.storage.postgres import PostgresConnection

    with psycopg.connect(url, row_factory=dict_row) as raw:
        connection = PostgresConnection(raw)
        connection.execute(
            "CREATE TEMP TABLE inventory_runs (run_id TEXT, status TEXT, started_at TEXT,"
            "completed_at TEXT)"
        )
        connection.execute(
            "CREATE TEMP TABLE inventory_target_observations (run_id TEXT, target_identity TEXT,"
            "source TEXT, started_at TEXT, completed_at TEXT, status TEXT,"
            "raw_postings_received INTEGER, normalized_jobs INTEGER)"
        )
        for index, age in enumerate((2, 6, 10)):
            evidence = row("cocoon", age)
            connection.execute(
                "INSERT INTO inventory_runs VALUES (?,?,?,?)",
                (str(index), evidence["run_status"], evidence["run_started_at"],
                 evidence["run_completed_at"]),
            )
            connection.execute(
                "INSERT INTO inventory_target_observations VALUES (?,?,?,?,?,?,?,?)",
                (str(index), *(evidence[key] for key in (
                    "target_identity", "source", "started_at", "completed_at", "status",
                    "raw_postings_received", "normalized_jobs",
                ))),
            )
        found = priority._read_history(connection, ("greenhouse:cocoon", "greenhouse:reddit"))
        assert len(found) == 3
        assert priority._due([], {}, NOW)
        connection.execute("UPDATE inventory_target_observations SET status=repeat('x',40000)")
        assert priority._read_history(connection, ("greenhouse:cocoon",)) is None
