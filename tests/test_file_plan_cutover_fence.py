"""Disposable evidence for the prerequisites of a serialized plan cutover."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event

from test_delivery_profile_release_guards import (
    make_job,
    prepare,
    strict_fixture_brief,
)
from test_file_plan_alias_rehearsal import (
    NEW_FIXTURE,
    OLD_FIXTURE,
    PROFILE_ID,
    LostReply,
    _fixture,
)

from job_scout import live_runner, profile_delivery_runner
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.export.batch_sheets import sheet_destination
from job_scout.operator_clients import OperatorClientStore, brief_sha256
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import evaluate_recent_inventory, load_recent_inventory_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore


def _rehearse_locked_cas(repo, expected, registration, *, managed_brief=None):
    """Test-only CAS: proves the lock ordering, not a safe production cutover."""
    with repo.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        row = ClientDeliveryProfileStore._select(c, expected.client_id, expected.destination_id)
        if row is None or ClientDeliveryProfileStore._from_row(row) != expected:
            return "profile_changed"
        if expected.sourcing_plan_id != OLD_FIXTURE:
            return "unexpected_plan"
        observed = c.execute(
            "SELECT status,config_sha256 FROM client_sheet_destinations "
            "WHERE client_id=? AND destination_id=?",
            (expected.client_id, expected.destination_id),
        ).fetchone()
        if observed is None or (observed["status"], observed["config_sha256"]) != (
            "ready", registration.config_sha256,
        ):
            return "registration_changed"
        pending = c.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination IN (?,?) "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
            "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
            (expected.client_id, registration.logical_uri,
             sheet_destination(registration.spreadsheet_id, registration.tab_name)),
        ).fetchone()
        if pending is not None:
            return "pending"
        conflict = c.execute(
            "SELECT 1 FROM operator_clients WHERE client_id=? OR sourcing_plan_id=? LIMIT 1",
            (expected.client_id, NEW_FIXTURE),
        ).fetchone()
        if conflict is not None:
            return "authority_changed"
        now = datetime.now(UTC).isoformat()
        result = c.execute(
            "UPDATE client_delivery_profiles SET sourcing_plan_id=?,delivery_mode='review',updated_at=? "
            "WHERE client_id=? AND destination_id=? AND sourcing_plan_id=? AND updated_at=?",
            (NEW_FIXTURE, now, expected.client_id, expected.destination_id,
             OLD_FIXTURE, expected.updated_at.isoformat()),
        )
        assert result.rowcount == 1
        if managed_brief is not None:
            assert managed_brief.client_id == expected.client_id
            c.execute(
                "INSERT INTO operator_clients "
                "(client_id,display_name,destination_id,destination_name,sourcing_plan_id,"
                "search_brief_json,brief_sha256,brief_revision,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,1,?,?)",
                (expected.client_id, "Fixture client", expected.destination_id,
                 "Fixture destination", NEW_FIXTURE, managed_brief.model_dump_json(),
                 brief_sha256(managed_brief), now, now),
            )
    return "swapped_in_fixture"


def test_actual_prepare_finalize_pause_share_the_cutover_writer_lock(tmp_path, monkeypatch):
    repo, destination, gateway, _, _, _, _ = _fixture(tmp_path, monkeypatch, gateway=LostReply())
    profiles = ClientDeliveryProfileStore(repo)
    expected = profiles.get_by_control_id(PROFILE_ID)
    real_connect = repo.connect
    owners = set()

    class Observed:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE":
                owners.add(sys._getframe(1).f_code.co_qualname)
            return self.connection.execute(sql, *args)

    @contextmanager
    def connect():
        with real_connect() as c:
            yield Observed(c)

    monkeypatch.setattr(repo, "connect", connect)
    batch = prepare(repo, destination, [make_job("cutover-retained", "Fixture")])
    assert _rehearse_locked_cas(repo, expected, destination) == "pending"
    kwargs = {
        "repository": repo, "batch_id": batch.batch_id,
        "expected_generation_id": batch.generation_id, "sheets_gateway": gateway,
    }
    assert finalize_daily_batch(**kwargs).status == "failed"
    assert gateway.calls == 1
    assert _rehearse_locked_cas(repo, expected, destination) == "pending"
    assert finalize_daily_batch(**kwargs, reconcile_only=True).status == "delivered"
    assert gateway.calls == 1
    profiles.update_controls(expected, status="paused")
    assert _rehearse_locked_cas(repo, expected, destination) == "profile_changed"
    assert DailyBatchStore(repo).get(batch.batch_id).generation_id == batch.generation_id
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1
    assert {
        "DailyBatchStore.prepare", "DailyBatchStore.finalize",
        "ClientDeliveryProfileStore.update_controls", "_rehearse_locked_cas",
    } <= owners


def test_current_auto_preparation_is_not_fenced_by_a_plan_cas(tmp_path, monkeypatch):
    repo, destination, gateway, supply, run, _, _ = _fixture(tmp_path, monkeypatch)
    supply("cutover-late", "Fixture")
    DailyBatchStore(repo)
    profiles = ClientDeliveryProfileStore(repo)
    expected = profiles.update_controls(profiles.get_by_control_id(PROFILE_ID), delivery_mode="auto")
    entered, resume = Event(), Event()
    evaluate = live_runner.evaluate_recent_inventory

    def gated_evaluate(**kwargs):
        # This old runner already read the old plan and automatic mode.
        entered.set()
        assert resume.wait(8)
        return evaluate(**kwargs)

    monkeypatch.setattr(live_runner, "evaluate_recent_inventory", gated_evaluate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_runner = pool.submit(run)
        try:
            assert entered.wait(8)
            assert _rehearse_locked_cas(repo, expected, destination) == "swapped_in_fixture"
        finally:
            resume.set()
        result = old_runner.result(timeout=8)
    assert result["action"] == "release_blocked_profile"
    late = DailyBatchStore(repo).recover_unresolved(expected.client_id, destination.logical_uri)
    assert late is not None and late.status == "prepared"
    assert late.request.include_needs_review is False
    assert late.request.evidence_scope_id.startswith(OLD_FIXTURE + ":")
    assert len(gateway.values) == 1  # Late work not sent, but it can block a safe first run.
    assert profiles.get_by_control_id(PROFILE_ID).delivery_mode == "review"


def test_retained_scope_timestamp_is_not_successful_new_inventory(tmp_path, monkeypatch):
    repo, _, _, supply, _, _, _ = _fixture(tmp_path, monkeypatch)
    job = supply("same-source-observation", "Fixture")
    at = datetime.now(UTC)
    InventoryRunStore(repo)
    brief = strict_fixture_brief()
    first = load_recent_inventory_snapshot(repository=repo, evaluated_at=at)
    second = load_recent_inventory_snapshot(repository=repo, evaluated_at=at + timedelta(seconds=1))
    assert first.jobs == second.jobs
    assert [(j.id, j.content_fingerprint) for j in first.jobs] == [(job.id, job.content_fingerprint)]
    reports = [
        evaluate_recent_inventory(repository=repo, brief=brief, evaluated_at=s.evaluated_at, snapshot=s)[0]
        for s in (first, second)
    ]
    assert reports[0].run_id != reports[1].run_id
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM inventory_runs").fetchone()[0] == 0


def test_exact_managed_brief_leaves_same_client_sibling_file_brief_unchanged(tmp_path, monkeypatch):
    repo, destination, _, _, _, _, _ = _fixture(tmp_path, monkeypatch)
    profiles = ClientDeliveryProfileStore(repo)
    current = profiles.get_by_control_id(PROFILE_ID)

    class SiblingSheet:
        def sheet_metadata(self, _):
            return [{"sheet_id": 1, "title": "Jobs"}]

        def read_rows(self, *_):
            return [["Role", "Company", "URL"]]

        read_table_rows = read_rows

    ClientSheetDestinationStore(repo).register_google_sheet(
        client_id=current.client_id, destination_id="sibling",
        display_name="Sibling fixture", spreadsheet="sheet456", tab_name="Jobs",
        column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL"},
        gateway=SiblingSheet(),
    )
    profiles.upsert(
        client_id=current.client_id, destination_id="sibling", sourcing_plan_id=OLD_FIXTURE,
        daily_quota=5, status="active", delivery_mode="review", timezone="UTC",
    )
    managed = strict_fixture_brief()
    file_brief = tmp_path / "one-brief.json"
    file_bytes = file_brief.read_bytes()
    DailyBatchStore(repo)
    assert _rehearse_locked_cas(repo, current, destination, managed_brief=managed) == "swapped_in_fixture"
    lookup = OperatorClientStore(repo)
    assert lookup.get_for_profile(current.client_id, current.destination_id).brief == managed
    assert lookup.get_for_profile(current.client_id, "sibling") is None
    actual = {}

    def capture(config, **kwargs):
        actual[config.destination_id] = kwargs.get("brief_override")
        return {"action": "verified_fixture_route"}

    monkeypatch.setattr(profile_delivery_runner, "GoogleSheetsGateway", SiblingSheet)
    monkeypatch.setattr(profile_delivery_runner, "run_once", capture)
    for control in (PROFILE_ID, delivery_profile_control_id(current.client_id, "sibling")):
        result = profile_delivery_runner.run_active_profiles(
            database_path=tmp_path / "fixture.db", plan_dir=tmp_path / "plans",
            reports_dir=tmp_path / "reports", control_id=control,
        )
        assert result[0]["action"] == "verified_fixture_route"
    assert actual == {current.destination_id: managed, "sibling": None}
    assert file_brief.read_bytes() == file_bytes
    assert load_search_brief(file_brief).work_mode.reject_recurring_in_person_attendance is False
