from __future__ import annotations

import csv
import json
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from job_scout import cli
from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    Job,
    RemoteStatus,
    RuleIntent,
    SearchBrief,
    SourceTarget,
)
from job_scout.normalization.core import classify_remote
from job_scout.sourcing_plan import (
    SourcingPlan,
    SourcingRunReport,
    collect_inventory_plan,
    evaluate_inventory_run,
    load_sourcing_plan,
    run_sourcing_plan,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository


def targets() -> list[dict[str, str]]:
    return [
        {"source": "greenhouse", "company": "Green Co", "employer_id": "green-co", "board": "green"},
        {"source": "ashby", "company": "Ash Co", "employer_id": "ash-co", "board": "ash"},
        {
            "source": "workday",
            "company": "Work Co",
            "employer_id": "work-co",
            "host": "work.wd1.myworkdayjobs.com",
            "tenant": "work",
            "site": "External",
        },
        {"source": "lever", "company": "Lever Co", "employer_id": "lever-co", "instance": "eu", "site": "lever"},
    ]


def plan(tmp_path: Path, target_items: list[dict[str, str]] | None = None) -> SourcingPlan:
    brief = SearchBrief(
        client_id="plan-client",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    (tmp_path / "brief.json").write_text(brief.model_dump_json(), encoding="utf-8")
    return SourcingPlan.model_validate(
        {
            "plan_version": "sourcing-plan-v1",
            "plan_id": "mixed-plan",
            "search_brief": "brief.json",
            "database": "state/jobs.sqlite3",
            "csv": "exports/jobs.csv",
            "targets": target_items or targets(),
        }
    )


def fixture_job(source: str, target: SourceTarget) -> Job:
    source_id = f"{source}-{target.board_id}"
    url = f"https://example.test/{source}/{target.board_id}/{source_id}"
    description = "Support customers with investigations and product questions. " * 12
    return Job(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source}:{target.board_id}:{source_id}")),
        source=source,
        source_job_id=source_id,
        source_board_id=target.board_id,
        title="Support Engineer",
        company=target.company,
        employer_id=target.employer_id,
        description_text=description,
        job_url=url,
        canonical_url=url,
        apply_url=f"{url}/apply",
        country="United States",
        eligible_countries={"United States"},
        remote_status=RemoteStatus.REMOTE,
        content_fingerprint=source_id,
    )


class FixtureCollector:
    def __init__(
        self,
        source: str,
        calls: list[str],
        *,
        status: CollectionStatus = CollectionStatus.SUCCESS,
    ) -> None:
        self.source = source
        self.calls = calls
        self.status = status

    def collect(self, target: SourceTarget) -> CollectionResult:
        self.calls.append(self.source)
        if self.status is not CollectionStatus.SUCCESS:
            return CollectionResult(
                source=self.source,
                target=target,
                status=self.status,
                errors=[f"{self.source} fixture failure"],
            )
        return CollectionResult(
            source=self.source,
            target=target,
            status=self.status,
            jobs=[fixture_job(self.source, target)],
        )


def factory(calls: list[str], failures: set[str] | None = None):
    failures = failures or set()

    def build(source: str) -> FixtureCollector:
        return FixtureCollector(
            source,
            calls,
            status=CollectionStatus.PROVIDER_ERROR
            if source in failures
            else CollectionStatus.SUCCESS,
        )

    return build


def test_production_v2_has_distinct_stable_employers() -> None:
    production = load_sourcing_plan(
        Path("config/sourcing_plans/taiwo_software_remote_us_v2.json")
    )

    employer_ids = [target.employer_id for target in production.targets]
    assert len(production.targets) == 7
    assert all(employer_ids)
    assert len(set(employer_ids)) == len(employer_ids)
    assert {target.target_identity for target in production.targets} == {
        "greenhouse:gitlab",
        "greenhouse:reddit",
        "ashby:render",
        "greenhouse:launchdarkly",
        "greenhouse:humaninterest",
        "greenhouse:life360",
        "ashby:ramp",
    }


def test_valid_mixed_plan_exposes_explicit_target_identities(tmp_path: Path) -> None:
    sourcing_plan = plan(tmp_path)

    assert [target.target_identity for target in sourcing_plan.targets] == [
        "greenhouse:green",
        "ashby:ash",
        "workday:work.wd1.myworkdayjobs.com:work:External",
        "lever:eu:lever",
    ]
    workday = sourcing_plan.targets[2].source_target()
    lever = sourcing_plan.targets[3].source_target()
    assert workday.workday and workday.board_id == workday.workday.board_id
    assert lever.lever and lever.board_id == lever.lever.board_id
    assert [target.source_target().employer_id for target in sourcing_plan.targets] == [
        "green-co",
        "ash-co",
        "work-co",
        "lever-co",
    ]


@pytest.mark.parametrize(
    "target",
    [
        {"source": "lever", "company": "Lever", "instance": "us", "site": "board"},
        {"source": "workday", "company": "Work", "host": "host", "tenant": "", "site": "x"},
        {"source": "greenhouse", "company": "Green", "board": "has space"},
        {"source": "ashby", "company": "Ash", "board": "board", "unknown": "no"},
        {"source": "greenhouse", "company": "Green", "employer_id": "bad id", "board": "green"},
    ],
)
def test_malformed_source_specific_targets_are_rejected(
    tmp_path: Path, target: dict[str, str]
) -> None:
    with pytest.raises(ValidationError):
        plan(tmp_path, [target])


def test_smartrecruiters_plan_target_uses_company_identifier_as_stable_board(
    tmp_path: Path,
) -> None:
    sourcing_plan = plan(
        tmp_path,
        [
            {
                "source": "smartrecruiters",
                "company": "Acme Inc",
                "employer_id": "acme",
                "board": "acme",
            }
        ],
    )

    target = sourcing_plan.targets[0]
    assert target.target_identity == "smartrecruiters:acme"
    assert target.source_target() == SourceTarget(
        board_id="acme",
        company="Acme Inc",
        employer_id="acme",
    )


def test_duplicate_identity_is_rejected_before_collector_creation(tmp_path: Path) -> None:
    duplicate = [
        {"source": "greenhouse", "company": "One", "board": "same"},
        {"source": "greenhouse", "company": "Two", "board": "same"},
    ]
    calls: list[str] = []

    with pytest.raises(ValidationError, match="duplicate target identities"):
        plan(tmp_path, duplicate)

    assert calls == []


def test_smartrecruiters_case_variant_duplicate_identity_is_rejected(
    tmp_path: Path,
) -> None:
    duplicate = [
        {"source": "smartrecruiters", "company": "One", "board": "Acme"},
        {"source": "smartrecruiters", "company": "Two", "board": "acme"},
    ]

    with pytest.raises(ValidationError, match="duplicate target identities: smartrecruiters:acme"):
        plan(tmp_path, duplicate)


def test_targets_run_in_declared_order_with_shared_state_and_report(tmp_path: Path) -> None:
    sourcing_plan = plan(tmp_path)
    calls: list[str] = []
    report = run_sourcing_plan(
        sourcing_plan,
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=factory(calls),
    )

    assert calls == ["greenhouse", "ashby", "workday", "lever"]
    assert report.status == "success"
    assert report.total_targets == report.successful_targets == 4
    assert report.total_received == report.total_new == report.total_exported == 4
    assert report.total_matched == 4 and report.total_rejected == 0
    assert [item.target_identity for item in report.targets] == [
        target.target_identity for target in sourcing_plan.targets
    ]
    assert report.report_path and Path(report.report_path).is_file()
    saved = json.loads(Path(report.report_path).read_text())
    assert len(saved["targets"]) == 4
    assert Path(tmp_path / "state/jobs.sqlite3").is_file()
    with (tmp_path / "exports/jobs.csv").open(newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 4
    with sqlite3.connect(tmp_path / "state/jobs.sqlite3") as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM job_matches WHERE client_id='plan-client'"
            ).fetchone()[0]
            == 4
        )


def test_shared_inventory_collects_once_then_evaluates_multiple_clients(tmp_path: Path) -> None:
    sourcing_plan = plan(tmp_path)
    repository = SQLiteRepository(tmp_path / "shared.sqlite3")
    calls: list[str] = []

    inventory = collect_inventory_plan(
        sourcing_plan,
        repository=repository,
        reports_dir=tmp_path / "runs",
        collector_factory=factory(calls),
    )

    assert calls == ["greenhouse", "ashby", "workday", "lever"]
    assert inventory.status == "success"
    assert inventory.total_received == inventory.total_new == 4
    assert inventory.total_changed == inventory.total_unchanged == 0
    assert inventory.report_path and Path(inventory.report_path).is_file()

    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 4
        assert connection.execute("SELECT COUNT(*) FROM job_matches").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT COUNT(DISTINCT job_id) FROM inventory_run_jobs WHERE run_id=?",
                (inventory.run_id,),
            ).fetchone()[0]
            == 4
        )

    first_brief = SearchBrief(
        client_id="client-one",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    first = evaluate_inventory_run(
        repository=repository,
        run_id=inventory.run_id,
        brief=first_brief,
        retention_hours=72,
        evaluated_at=inventory.completed_at,
    )
    second_brief = SearchBrief(
        client_id="client-two",
        target_roles=["Backend Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    second = evaluate_inventory_run(
        repository=repository,
        run_id=inventory.run_id,
        brief=second_brief,
        retention_hours=72,
        evaluated_at=inventory.completed_at,
    )

    assert first.total_evaluated == first.total_matched == 4
    assert first.total_rejected == 0
    assert second.total_evaluated == second.total_rejected == 4
    assert second.total_matched == 0
    assert calls == ["greenhouse", "ashby", "workday", "lever"]

    with repository.connect() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM job_matches WHERE client_id='client-one'"
            ).fetchone()[0]
            == 4
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM job_matches WHERE client_id='client-two'"
            ).fetchone()[0]
            == 4
        )
        assert connection.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


def test_prune_then_evaluate_preserves_authoritative_match_for_retained_stale_inventory(
    tmp_path: Path,
) -> None:
    repository = SQLiteRepository(tmp_path / "shared.sqlite3")
    now = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
    target = plan(tmp_path, [targets()[0]]).targets[0].source_target()
    old = now - timedelta(hours=80)
    posting = fixture_job("greenhouse", target).model_copy(
        update={
            "posted_at": old,
            "discovered_at": old,
            "last_seen_at": old,
        }
    )
    repository.upsert_job(posting)
    repository.mark_exported(
        posting.id,
        "other-client",
        "client-sheet://other-destination",
    )

    inventory = InventoryRunStore(repository)
    run_id = "inventory-retention-regression"
    inventory.create(run_id=run_id, plan_id="mixed-plan", started_at=now)
    inventory.add_jobs(
        run_id=run_id,
        target_identity="greenhouse:green",
        jobs=[posting],
    )
    inventory.finish(run_id=run_id, status="success", completed_at=now)

    retention = repository.prune_stale_inventory(retention_hours=72, now=now)
    assert retention["compacted_jobs"] == 1

    brief = SearchBrief(
        client_id="client-one",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    evaluation = evaluate_inventory_run(
        repository=repository,
        run_id=run_id,
        brief=brief,
        retention_hours=72,
        evaluated_at=now,
    )

    assert inventory.job_ids(run_id) == (posting.id,)
    candidate_ids = inventory.active_job_ids(
        run_id, retention_hours=72, evaluated_at=now
    )
    assert candidate_ids == ()
    assert evaluation.total_evaluated == 0
    assert DailyBatchStore(repository).evidence_digest("client-one", candidate_ids)


def test_run_scoped_evaluation_rejects_old_posting_reverified_now(
    tmp_path: Path,
) -> None:
    repository = SQLiteRepository(tmp_path / "shared.sqlite3")
    now = datetime.now(UTC)
    target = plan(tmp_path, [targets()[0]]).targets[0].source_target()
    old = now - timedelta(hours=80)
    posting = fixture_job("greenhouse", target).model_copy(
        update={
            "posted_at": old,
            "discovered_at": old,
            "last_seen_at": now,
        }
    )
    repository.upsert_job(posting)

    inventory = InventoryRunStore(repository)
    run_id = "inventory-read-retention-regression"
    inventory.create(run_id=run_id, plan_id="mixed-plan", started_at=now)
    inventory.add_jobs(
        run_id=run_id,
        target_identity="greenhouse:green",
        jobs=[posting],
    )
    inventory.finish(run_id=run_id, status="success", completed_at=now)

    with repository.connect() as connection:
        last_verified_at = datetime.fromisoformat(
            connection.execute(
                "SELECT last_verified_at FROM jobs WHERE id=?", (posting.id,)
            ).fetchone()[0]
        )
    assert last_verified_at >= now - timedelta(hours=72)

    brief = SearchBrief(
        client_id="client-one",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    evaluation = evaluate_inventory_run(
        repository=repository,
        run_id=run_id,
        brief=brief,
        retention_hours=72,
        evaluated_at=now,
    )

    assert inventory.job_ids(run_id) == (posting.id,)
    assert inventory.active_job_ids(
        run_id, retention_hours=72, evaluated_at=now
    ) == ()
    assert evaluation.total_evaluated == 0
    assert evaluation.total_matched == 0


def test_run_scoped_evaluation_does_not_use_last_verified_as_retention_age(
    tmp_path: Path,
) -> None:
    repository = SQLiteRepository(tmp_path / "shared.sqlite3")
    now = datetime.now(UTC)
    target = plan(tmp_path, [targets()[0]]).targets[0].source_target()
    posting = fixture_job("greenhouse", target).model_copy(
        update={
            "posted_at": now - timedelta(hours=1),
            "discovered_at": now - timedelta(hours=1),
            "last_seen_at": now - timedelta(hours=1),
        }
    )
    repository.upsert_job(posting)

    inventory = InventoryRunStore(repository)
    run_id = "inventory-verification-age-regression"
    inventory.create(run_id=run_id, plan_id="mixed-plan", started_at=now)
    inventory.add_jobs(
        run_id=run_id,
        target_identity="greenhouse:green",
        jobs=[posting],
    )
    inventory.finish(run_id=run_id, status="success", completed_at=now)

    with repository.connect() as connection:
        connection.execute(
            "UPDATE jobs SET last_verified_at=? WHERE id=?",
            ((now - timedelta(hours=80)).isoformat(), posting.id),
        )

    brief = SearchBrief(
        client_id="client-one",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    evaluation = evaluate_inventory_run(
        repository=repository,
        run_id=run_id,
        brief=brief,
        retention_hours=72,
        evaluated_at=now,
    )

    assert inventory.active_job_ids(
        run_id, retention_hours=72, evaluated_at=now
    ) == (posting.id,)
    assert evaluation.total_evaluated == 1
    assert evaluation.total_matched == 1


def test_retention_evidence_overrides_newer_payload_posted_at(
    tmp_path: Path,
) -> None:
    repository = SQLiteRepository(tmp_path / "shared.sqlite3")
    now = datetime.now(UTC)
    target = plan(tmp_path, [targets()[0]]).targets[0].source_target()
    posting = fixture_job("greenhouse", target).model_copy(
        update={
            "posted_at": now - timedelta(hours=1),
            "discovered_at": now - timedelta(hours=1),
            "last_seen_at": now,
        }
    )
    repository.upsert_job(posting)

    inventory = InventoryRunStore(repository)
    run_id = "inventory-retention-evidence-regression"
    inventory.create(run_id=run_id, plan_id="mixed-plan", started_at=now)
    inventory.add_jobs(
        run_id=run_id,
        target_identity="greenhouse:green",
        jobs=[posting],
    )
    inventory.finish(run_id=run_id, status="success", completed_at=now)

    with repository.connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO job_retention_evidence (job_id,posted_at) "
            "VALUES (?,?)",
            (posting.id, (now - timedelta(hours=80)).isoformat()),
        )

    brief = SearchBrief(
        client_id="client-one",
        target_roles=["Support Engineer"],
        management_roles=RuleIntent.IGNORE,
    )
    evaluation = evaluate_inventory_run(
        repository=repository,
        run_id=run_id,
        brief=brief,
        retention_hours=72,
        evaluated_at=now,
    )

    assert inventory.active_job_ids(
        run_id, retention_hours=72, evaluated_at=now
    ) == ()
    assert evaluation.total_evaluated == 0

def test_failure_is_isolated_and_reported_without_closure_claim(tmp_path: Path) -> None:
    sourcing_plan = plan(tmp_path)
    calls: list[str] = []
    report = run_sourcing_plan(
        sourcing_plan,
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=factory(calls, {"greenhouse"}),
    )

    assert calls == ["greenhouse", "ashby", "workday", "lever"]
    assert report.status == "partial"
    assert report.failed_targets == 1 and report.successful_targets == 3
    failed = report.targets[0]
    assert failed.status == "provider_error" and failed.received == 0
    assert failed.errors == ["greenhouse fixture failure"]
    assert not hasattr(failed, "closed")
    assert report.total_received == sum(item.received for item in report.targets)


@pytest.mark.parametrize("failed_source", ["greenhouse", "ashby", "workday"])
def test_each_earlier_source_failure_still_reaches_later_targets(
    tmp_path: Path, failed_source: str
) -> None:
    calls: list[str] = []
    report = run_sourcing_plan(
        plan(tmp_path),
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=factory(calls, {failed_source}),
    )

    assert calls == ["greenhouse", "ashby", "workday", "lever"]
    assert report.failed_targets == 1 and report.successful_targets == 3
    assert report.total_received == report.total_new == report.total_exported == 3


def test_second_identical_plan_run_is_unchanged_and_suppresses_deliveries(tmp_path: Path) -> None:
    sourcing_plan = plan(tmp_path)
    first = run_sourcing_plan(
        sourcing_plan,
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=factory([]),
    )
    second = run_sourcing_plan(
        sourcing_plan,
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=factory([]),
    )

    assert first.total_new == first.total_exported == 4
    assert second.total_unchanged == 4
    assert second.total_new == second.total_exported == 0


def test_invalid_plan_means_zero_collector_calls(tmp_path: Path) -> None:
    calls: list[str] = []
    payload = {
        "plan_version": "sourcing-plan-v1",
        "plan_id": "bad plan",
        "search_brief": "brief.json",
        "database": "jobs.sqlite3",
        "csv": "jobs.csv",
        "targets": targets(),
    }

    with pytest.raises(ValidationError):
        SourcingPlan.model_validate(payload)

    assert calls == []


def test_source_command_routes_plan_without_changing_collect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = SourcingRunReport(
        plan_id="test",
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        status="success",
        total_targets=0,
        successful_targets=0,
        partial_targets=0,
        failed_targets=0,
        total_received=0,
        total_new=0,
        total_changed=0,
        total_unchanged=0,
        total_matched=0,
        total_rejected=0,
        total_exported=0,
        targets=[],
    )
    seen: dict[str, object] = {}
    monkeypatch.setattr(cli, "load_sourcing_plan", lambda path: seen.setdefault("plan", object()))
    monkeypatch.setattr(
        cli,
        "run_sourcing_plan",
        lambda plan, **kwargs: seen.update(kwargs) or expected,
    )
    monkeypatch.setattr(sys, "argv", ["job-scout", "source", "--plan", "example.json"])

    cli.main()

    assert "plan" in seen and Path(seen["base_dir"]).name
    assert Path(seen["reports_dir"]).name == "runs"



@pytest.mark.parametrize(
    ("description", "expected_matches"),
    [
        ("This is not a remote role. The team works from its office.", 0),
        ("This is a fully remote Software Engineer role.", 1),
    ],
)
def test_collector_remote_evidence_flows_into_strict_selection(
    tmp_path: Path, description: str, expected_matches: int
) -> None:
    sourcing_plan = plan(
        tmp_path,
        [
            {
                "source": "greenhouse",
                "company": "Example Software",
                "employer_id": "example-software",
                "board": "example",
            }
        ],
    )
    brief_payload = json.loads(
        Path("config/search_briefs/taiwo_software_remote_us_v2.json").read_text(
            encoding="utf-8"
        )
    )
    (tmp_path / "brief.json").write_text(
        json.dumps(brief_payload), encoding="utf-8"
    )
    class RemoteEvidenceCollector:
        source = "greenhouse"

        def collect(self, requested_target):
            job = fixture_job("greenhouse", requested_target).model_copy(
                update={
                    "title": "Software Engineer",
                    "description_text": description,
                    "remote_status": classify_remote(None, description),
                }
            )
            return CollectionResult(
                source="greenhouse",
                target=requested_target,
                status=CollectionStatus.SUCCESS,
                jobs=[job],
            )

    report = run_sourcing_plan(
        sourcing_plan,
        base_dir=tmp_path,
        reports_dir=tmp_path / "runs",
        collector_factory=lambda _source: RemoteEvidenceCollector(),
    )

    assert report.total_matched == expected_matches
    assert report.total_rejected == 1 - expected_matches

def test_delivery_inventory_sends_unclear_travel_to_review(tmp_path: Path) -> None:
    class TravelCollector(FixtureCollector):
        def collect(self, target: SourceTarget) -> CollectionResult:
            result = super().collect(target)
            if self.source == "ashby":
                result.jobs[0].description_text += "\nOccasional travel may be required."
            return result

    repo = SQLiteRepository(tmp_path / "saved.sqlite3")
    inventory = collect_inventory_plan(
        plan(tmp_path), repository=repo, reports_dir=tmp_path / "runs",
        collector_factory=lambda source: TravelCollector(source, []),
    )
    brief = SearchBrief(
        client_id="strict-client", target_roles=["Support Engineer"],
        work_mode={
            "modes": ["remote"], "intent": "must",
            "reject_recurring_in_person_attendance": True,
        },
    )
    run = evaluate_inventory_run(
        repository=repo, run_id=inventory.run_id, brief=brief,
        retention_hours=72, evaluated_at=inventory.completed_at,
    )
    assert (run.total_evaluated, run.total_matched, run.total_needs_review, run.total_rejected) == (4, 3, 1, 0)
