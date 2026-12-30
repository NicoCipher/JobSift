import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from job_scout import source_discovery as runner
from job_scout.reviewed_greenhouse_seeds import REVIEWED_GREENHOUSE_DISCOVERY_SOURCE
from job_scout.storage.discovery_renewal_budget import (
    RenewalBudgetEvidence,
    RenewalOpportunity,
    validated_evidence,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 14, 17, 30, tzinfo=UTC)
AGE = timedelta(hours=48)


def key(name):
    return f"greenhouse:budget-fixture-{name}"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    return SourceDiscoveryStore(SQLiteRepository(tmp_path / "budget.sqlite"))


def seed(store, name, checked=None, *, due=None, classification="active"):
    identity = key(name)
    discovered = NOW - timedelta(days=3)
    with store.repository.connect() as connection:
        connection.execute(
            "INSERT INTO source_discovery_targets "
            "(target_identity,source,coordinates_json,company_hint,first_discovered_at,"
            "last_discovered_at,last_discovery_source,last_discovery_crawl_id,last_discovery_url,"
            "latest_health_classification,latest_health_checked_at,latest_health_evidence_sha256,"
            "admitted,admitted_at,next_health_check_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identity, "greenhouse", json.dumps({"board_token": identity.split(":")[1]}),
                "Synthetic board", discovered.isoformat(), discovered.isoformat(),
                "fixture", "fixture", "https://example.invalid/fixture",
                classification if checked is not None else None,
                checked.isoformat() if checked is not None else None,
                ("a" * 64) if checked is not None else None,
                int(checked is not None),
                discovered.isoformat() if checked is not None else None,
                due.isoformat() if due is not None else None,
            ),
        )


def opportunity(start=NOW, length=timedelta(minutes=5), unused=300, reserved=()):
    return RenewalOpportunity(start, start + length, unused, reserved)


def exercise_renewal_selector(store):
    for index in range(300):
        seed(store, f"old-{index:03}", NOW - AGE - timedelta(hours=1))
    seed(store, "fresh", NOW - AGE + timedelta(minutes=15))
    seed(store, "future", NOW - timedelta(hours=23), due=NOW + timedelta(hours=1))
    for index in range(20):
        seed(store, f"new-{index:03}")

    baseline = store.health_candidates(now=NOW, limit=300)
    assert len(baseline) == 300
    assert all(row["target_identity"].startswith(key("old-")) for row in baseline)
    proof = RenewalBudgetEvidence(
        NOW, opportunity(),
        (opportunity(NOW + timedelta(hours=2), unused=1, reserved=(key("future"),)),),
        tuple(key(f"old-{index:03}") for index in range(280, 299)),
    )
    # An ordinary current-protected fresh row is missing: change nothing.
    assert store.health_candidates(now=NOW, limit=300, renewal_budget=proof) == baseline
    assert store.health_candidates(
        now=NOW, limit=300, renewal_budget=proof, rotate_saturated_ordinary=True,
    ) == baseline
    with store.repository.connect() as connection:
        connection.execute(
            "DELETE FROM source_discovery_targets WHERE target_identity=?", (key("old-299"),),
        )
    baseline = store.health_candidates(now=NOW, limit=300)
    selected = store.health_candidates(now=NOW, limit=300, renewal_budget=proof)
    assert len(selected) == 300
    assert selected[0]["target_identity"] == key("fresh")
    assert [row["target_identity"] for row in selected[281:296]] == [
        key(f"new-{index:03}") for index in range(15)
    ]
    assert all(row["health_selection_reason"] == "budget_first_probe" for row in selected[281:296])
    assert selected[1:281] == baseline[:280]
    assert selected[296:] == baseline[280:284]
    assert store.health_candidates(now=NOW, limit=300) == baseline
    assert store.health_candidates(
        now=NOW, limit=300, renewal_budget=proof, rotate_saturated_ordinary=True,
    ) == selected

    for invalid in (
        replace(proof, current=opportunity(unused=299)),
        replace(proof, current=opportunity(length=timedelta(minutes=15))),  # exactly expires
        replace(proof, future=()),
        replace(proof, future=(
            opportunity(NOW + timedelta(hours=25), unused=1, reserved=(key("future"),)),
        )),  # exactly expires
        replace(proof, future=(
            opportunity(NOW + timedelta(minutes=1), unused=1, reserved=(key("future"),)),
        )),  # overlaps current slot
        replace(proof, future=(replace(proof.future[0], unused_checks=0),)),
        replace(proof, selected_at=NOW - timedelta(seconds=1)),
        replace(proof, deferrable_overdue=(key("fresh"),)),
        replace(proof, deferrable_overdue=()),
    ):
        assert store.health_candidates(now=NOW, limit=300, renewal_budget=invalid) == baseline
        assert store.health_candidates(
            now=NOW, limit=300, renewal_budget=invalid, rotate_saturated_ordinary=True,
        ) == baseline


def test_selector_replaces_only_fifteen_strictly_overdue_choices(store):
    exercise_renewal_selector(store)


def test_existing_first_probe_and_routine_choices_are_preserved(store):
    seed(store, "due", NOW - timedelta(hours=45))
    seed(store, "retry", NOW - timedelta(hours=30), classification="validation_failed")
    for index in range(17):
        seed(store, f"old-{index:03}", NOW - AGE - timedelta(hours=1))
    seed(store, "new")
    baseline = store.health_candidates(now=NOW, limit=20)
    assert len(baseline) == 20
    assert {row["target_identity"] for row in baseline} >= {key("due"), key("retry"), key("new")}
    proof = RenewalBudgetEvidence(NOW, opportunity(unused=20), (), (key("old-016"),))
    assert store.health_candidates(now=NOW, limit=20, renewal_budget=proof) == baseline


def test_folded_windows_use_utc_instants_and_exact_boundaries():
    ny = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 0, 55, tzinfo=ny)
    end = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1)
    overlaps = datetime(2026, 11, 1, 1, 45, tzinfo=ny, fold=0)
    future_end = datetime(2026, 11, 1, 2, 5, tzinfo=ny)

    def verify(current, later_start, selected_at=start, current_end=end):
        return validated_evidence(
            RenewalBudgetEvidence(
                selected_at,
                RenewalOpportunity(start, current_end, 20),
                (RenewalOpportunity(later_start, future_end, 1),),
                (key("old"),),
            ),
            current=current, limit=20, admission_max_age_hours=48, expiry_guard_hours=6,
        )

    assert end.astimezone(UTC) > overlaps.astimezone(UTC)
    assert verify(start, overlaps) is None
    assert verify(start, end.astimezone(UTC) - timedelta(microseconds=1)) is None
    valid = verify(start, end.astimezone(UTC))
    assert valid is not None
    assert valid.current.complete_by == valid.future[0].starts_at
    assert valid.current.complete_by.tzinfo is UTC
    assert verify(start, end, current_end=start) is None
    assert verify(start, end, selected_at=start.replace(tzinfo=None)) is None
    # Same wall time can refer to different instants, so the invocation cannot
    # bind a selection recorded in the other fold.
    early_end = end.replace(fold=0)
    assert early_end == end  # Ordinary datetime equality ignores this fold.
    wrong_fold = RenewalBudgetEvidence(
        early_end,
        RenewalOpportunity(early_end, future_end, 20),
        (),
        (key("old"),),
    )
    assert validated_evidence(
        wrong_fold, current=end, limit=20, admission_max_age_hours=48, expiry_guard_hours=6,
    ) is None


@pytest.mark.parametrize(
    ("elapsed", "expected_new", "expected_review_holds"),
    [(0, 1, 0), (1, 0, 1), (2, 0, 1), (300_000_000, 0, 0)],
)
def test_runtime_exercises_real_selector_without_provider_or_workflow(
    monkeypatch, store, tmp_path, elapsed, expected_new, expected_review_holds,
):
    seed(store, "fresh", NOW - AGE + timedelta(minutes=15))
    for index in range(19):
        seed(store, f"old-{index:03}", NOW - AGE - timedelta(hours=1))
    seed(store, "new")
    authority = NOW - AGE + timedelta(microseconds=1)
    with store.repository.connect() as connection:
        connection.execute(
            "UPDATE source_discovery_targets SET first_discovered_at=?, "
            "last_discovery_source=? WHERE target_identity=?",
            (authority.isoformat(), REVIEWED_GREENHOUSE_DISCOVERY_SOURCE, key("new")),
        )
    probed = []

    def fake_probe(self, candidate, *, request_guard=None):
        if request_guard is not None:
            assert request_guard()
        probed.append(candidate["target_identity"])
        assert candidate["source"] == "greenhouse"
        return {"classification": "valid_empty", "current_postings": 0}

    monkeypatch.setattr(
        runner, "utc_now", lambda: NOW + timedelta(microseconds=elapsed if probed else 0),
    )
    monkeypatch.setattr(runner.httpx, "Client", lambda **_kwargs: nullcontext(object()))
    monkeypatch.setattr(runner, "create_repository", lambda path: store.repository)
    monkeypatch.setattr(runner.SourceAdmissionProbe, "probe", fake_probe)
    monkeypatch.setattr(runner, "load_production_registry", lambda _: runner.ProductionSourceRegistry(
        registry_id="fixture",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={}, targets=[],
    ))
    proof = RenewalBudgetEvidence(NOW, opportunity(unused=20), (), (key("old-018"),))
    result = runner.run_once(
        database=tmp_path / "unused.db",
        base_registry_path=tmp_path / "not-needed",
        output=tmp_path / "report.json",
        max_health_checks=20,
        skip_discovery=True,
        now=NOW,
        renewal_budget=proof,
    )
    assert len(probed) == result["health"]["checked"] == 19 + expected_new
    assert probed[0] == key("fresh")
    assert (key("new") in probed) is bool(expected_new)
    assert key("old-018") not in probed
    assert result["health"]["selection_reasons"].get("budget_first_probe", 0) == expected_new
    assert result["health"].get("expired_reviewed_before_probe", 0) == expected_review_holds
    assert result["health"]["newly_admitted"] == 0


def test_promoted_probe_cannot_retry_after_renewal_slot_closes(monkeypatch, store, tmp_path):
    seed(store, "fresh", NOW - AGE + timedelta(minutes=15))
    for index in range(19):
        seed(store, f"old-{index:03}", NOW - AGE - timedelta(hours=1))
    seed(store, "new")
    # This test uses the actual admission probe, so use canonical coordinates.
    with store.repository.connect() as connection:
        for row in connection.execute("SELECT target_identity FROM source_discovery_targets").fetchall():
            identity = row["target_identity"]
            connection.execute(
                "UPDATE source_discovery_targets SET coordinates_json=? WHERE target_identity=?",
                (json.dumps({"board": identity.split(":")[1]}), identity),
            )
    proof = RenewalBudgetEvidence(NOW, opportunity(unused=20), (), (key("old-018"),))
    clock = [NOW]
    probed = []
    original_client = httpx.Client

    def respond(request):
        board = request.url.path.split("/")[-2]
        probed.append(board)
        if board == key("new").split(":")[1] and probed.count(board) == 1:
            clock[0] = proof.current.complete_by
            return httpx.Response(429)
        return httpx.Response(200, json={"jobs": []})

    monkeypatch.setattr(runner, "utc_now", lambda: clock[0])
    monkeypatch.setattr(runner.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    monkeypatch.setattr(runner, "create_repository", lambda _path: store.repository)
    monkeypatch.setattr(runner, "load_production_registry", lambda _: runner.ProductionSourceRegistry(
        registry_id="fixture",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={}, targets=[],
    ))
    # Baseline selection uses 19 normal targets and one valid promoted probe.
    result = runner.run_once(
        database=tmp_path / "unused.db", base_registry_path=tmp_path / "not-needed",
        output=tmp_path / "report.json", max_health_checks=20,
        health_delay_seconds=0, skip_discovery=True, now=NOW, renewal_budget=proof,
    )
    assert len(probed) == 20
    assert probed.count(key("new").split(":")[1]) == 1
    assert key("old-018").split(":")[1] not in probed
    assert result["health"]["checked"] == 19
    assert result["health"]["local_authorization_holds"] == {"claim_burned_or_unknown": 1}
    with store.repository.connect() as connection:
        row = connection.execute(
            "SELECT latest_health_checked_at FROM source_discovery_targets WHERE target_identity=?",
            (key("new"),),
        ).fetchone()
    assert row["latest_health_checked_at"] is None
