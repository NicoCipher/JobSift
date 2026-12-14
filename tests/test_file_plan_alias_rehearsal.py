"""Exercise the file-plan ID change with disposable stores and a synthetic Sheet."""

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from test_delivery_profile_release_guards import (
    FakeSheet,
    make_job,
    setup_profile,
    strict_fixture_brief,
)

from job_scout import profile_delivery_runner
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.models import RemoteStatus
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.sourcing_plan import RecentInventorySnapshot, load_sourcing_plan
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.strict_generation_scope import Binding
from job_scout.strict_release_guard import guard_before_mutation

ROOT = Path("config/sourcing_plans")
ORIGINAL = ROOT / "taiwo_software_remote_us_v2.json"
ALIAS = ROOT / "software_remote_us_v2_file_alias.json"
OLD_FIXTURE = "software-us-v1"
NEW_FIXTURE = "software-us-file-alias"
PROFILE_ID = delivery_profile_control_id("client-a", "jobs")


def test_alias_changes_only_plan_id_and_uses_the_same_brief():
    original = load_sourcing_plan(ORIGINAL)
    alias = load_sourcing_plan(ALIAS)
    assert original.plan_id != alias.plan_id
    assert alias.model_copy(update={"plan_id": original.plan_id}) == original
    assert profile_delivery_runner.resolve_plan(ROOT, original.plan_id) == ORIGINAL.resolve()
    assert profile_delivery_runner.resolve_plan(ROOT, alias.plan_id) == ALIAS.resolve()
    assert (ALIAS.parent / alias.search_brief).resolve() == (
        ORIGINAL.parent / original.search_brief
    ).resolve()


def _fixture(tmp_path, monkeypatch, *, gateway=None, strict=False):
    for key in (
        "NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN",
        "JOBSIFT_STRICT_DELIVERY_BINDING",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    database = tmp_path / "fixture.db"
    repo = SQLiteRepository(database)
    gateway, destination, profiles, profile = setup_profile(repo, quota=5, gateway=gateway)
    plans = tmp_path / "plans"
    plans.mkdir()
    brief_path = tmp_path / "one-brief.json"
    brief = strict_fixture_brief()
    brief.work_mode.reject_recurring_in_person_attendance = strict
    brief_path.write_text(brief.model_dump_json(), encoding="utf-8")
    for name, plan_id in (("old.json", OLD_FIXTURE), ("alias.json", NEW_FIXTURE)):
        plan = json.loads(ORIGINAL.read_text(encoding="utf-8"))
        plan.update(plan_id=plan_id, search_brief="../one-brief.json")
        (plans / name).write_text(json.dumps(plan), encoding="utf-8")
    competitor = OperatorClientStore(repo).upsert(
        client_id="other-fixture-client", destination_id="other-fixture-dest",
        sourcing_plan_id=OLD_FIXTURE, display_name="Fixture competitor",
        destination_name="Fixture competitor destination",
        brief=brief.model_copy(update={"client_id": "other-fixture-client"}),
    )
    loaded = []
    evaluated_at = datetime.now(UTC)

    def snapshot(**kwargs):
        assert kwargs["retention_hours"] == 72
        return RecentInventorySnapshot(evaluated_at, 72, tuple(loaded))

    monkeypatch.setattr(profile_delivery_runner, "load_recent_inventory_snapshot", snapshot)
    monkeypatch.setattr(profile_delivery_runner, "GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setattr("job_scout.orchestration.daily_batch.GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plans))

    def supply(job_id, company):
        role = make_job(job_id, company).model_copy(update={
            "title": "Backend Engineer", "location_text": "Remote - US",
            "remote_status": RemoteStatus.REMOTE, "eligible_countries": ["United States"],
            "posted_at": evaluated_at - timedelta(hours=1),
        })
        loaded.append(role)
        repo.upsert_job(role)
        return role

    def run():
        return profile_delivery_runner.run_active_profiles(
            database_path=database, plan_dir=plans, reports_dir=tmp_path / "reports",
            control_id=PROFILE_ID,
        )[0]

    def switch_profile():
        before = profiles.get_by_control_id(PROFILE_ID)
        updated = profiles.upsert(
            client_id=profile.client_id, destination_id=profile.destination_id,
            sourcing_plan_id=NEW_FIXTURE, daily_quota=before.daily_quota, status=before.status,
            delivery_mode=before.delivery_mode, timezone=before.timezone,
        )
        assert updated.model_copy(update={
            "sourcing_plan_id": before.sourcing_plan_id, "updated_at": before.updated_at,
        }) == before
        assert profiles.get_by_control_id(PROFILE_ID) == updated
        assert OperatorClientStore(repo).get(competitor.client_id) == competitor
        return updated

    def bind_alias(*, enable_strict):
        if enable_strict:
            brief.work_mode.reject_recurring_in_person_attendance = True
            brief_path.write_text(brief.model_dump_json(), encoding="utf-8")
        binding = Binding(
            profile.client_id, profile.destination_id, NEW_FIXTURE, "file",
            brief_path.stem, sha256(brief_path.read_bytes()).hexdigest(),
        )
        monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))
        return binding

    return repo, destination, gateway, supply, run, switch_profile, bind_alias


def test_alias_changes_scope_key_but_preserves_delivery_identity(tmp_path, monkeypatch):
    repo, destination, gateway, supply, run, switch, _ = _fixture(tmp_path, monkeypatch)
    sent = supply("fixture-old", "First Fixture")
    store = DailyBatchStore(repo)
    result = run()
    assert result["action"] == "prepared"
    first = store.get(result["batch_id"])
    assert first.selected_count == 1
    delivered = finalize_daily_batch(
        repository=repo, batch_id=first.batch_id, expected_generation_id=first.generation_id,
        sheets_gateway=gateway,
    )
    assert delivered.status == "delivered"

    # The test holds the evaluation identity fixed. The original plan still
    # short-circuits, even when the synthetic fixture adds an eligible candidate.
    new = supply("fixture-new", "Second Fixture")
    assert run()["action"] == "already_ran_inventory_scope"
    switch()
    result = run()
    assert result["action"] == "prepared"
    second = store.get(result["batch_id"])
    assert first.request.brief_sha256 == second.request.brief_sha256
    assert first.request.brief_revision_id == second.request.brief_revision_id
    assert first.request.match_scope_id == second.request.match_scope_id
    assert first.request.destination_config_sha256 == second.request.destination_config_sha256
    assert second.request.destination_config_sha256 == destination.config_sha256
    assert first.request.client_id == second.request.client_id
    assert first.request.destination_id == second.request.destination_id
    assert first.request.destination == second.request.destination
    assert first.request.evidence_scope_id != second.request.evidence_scope_id
    assert first.request.idempotency_key != second.request.idempotency_key
    assert second.request.requested_quota == first.request.requested_quota - 1
    assert sent.id in second.request.candidate_job_ids
    assert [item.representative_job_id for item in second.items] == [new.id]
    assert store.get(first.batch_id).generation_id == first.generation_id
    assert store.get(first.batch_id).status == "delivered"
    assert len(gateway.values) == 2
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


class LostReply(FakeSheet):
    calls = 0

    def append_table_rows(self, spreadsheet_id, tab, rows):
        self.calls += 1
        super().append_table_rows(spreadsheet_id, tab, rows)
        raise OSError("fixture append landed; reply lost")


@pytest.mark.parametrize("mode", ["unpublished", "after_image", "same_policy"])
def test_alias_does_not_reset_existing_generation(tmp_path, monkeypatch, mode):
    gateway = LostReply() if mode == "after_image" else FakeSheet()
    repo, _, _, supply, run, switch, bind = _fixture(
        tmp_path, monkeypatch, gateway=gateway, strict=mode == "same_policy",
    )
    supply("fixture-before-cutover", "Fixture Employer")
    result = run()
    assert result["action"] == "prepared"
    batch = DailyBatchStore(repo).get(result["batch_id"])
    arguments = {
        "repository": repo, "batch_id": batch.batch_id,
        "expected_generation_id": batch.generation_id, "sheets_gateway": gateway,
    }
    if mode == "after_image":
        assert finalize_daily_batch(**arguments).status == "failed"
        assert gateway.calls == 1

    def identity():
        with repo.connect() as c:
            row = c.execute(
                "SELECT generation_id,export_before_sha256,export_after_sha256 "
                "FROM daily_batches WHERE batch_id=?", (batch.batch_id,),
            ).fetchone()
            return tuple(row)

    old_identity = identity()
    switch()
    binding = bind(enable_strict=mode != "same_policy")
    if mode == "same_policy":
        # Frozen scope deliberately does not bind the old plan ID. This
        # existing comparable generation is why cutover must require zero pending.
        assert batch.request.evidence_scope_id.startswith(OLD_FIXTURE + ":")
        assert batch.request.brief_sha256 == binding.digest
        assert guard_before_mutation(
            Path(repo.path), binding, requested_batch_id=batch.batch_id,
        ) is None
        assert len(gateway.values) == 1
    else:
        result = run()
        if mode == "unpublished":
            assert result["action"] == "strict_pending_scope_hold"
            assert DailyBatchStore(repo).get(batch.batch_id) == batch
            assert len(gateway.values) == 1
        else:
            assert result["action"] == "strict_prior_append_reconciled"
            assert DailyBatchStore(repo).get(batch.batch_id).status == "delivered"
            assert gate_is_delivered(repo, binding, batch.batch_id)
            assert gateway.calls == 1
            assert len(gateway.values) == 2
    assert identity() == old_identity


def gate_is_delivered(repo, binding, batch_id):
    return guard_before_mutation(Path(repo.path), binding, requested_batch_id=batch_id) == {
        "action": "strict_already_delivered", "batch_status": "delivered",
    }
