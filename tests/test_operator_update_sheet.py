"""Backend-only owner Sheet replacement, using a disposable repository and fake gateway."""
from __future__ import annotations

import base64
import json
import os
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from test_unresolved_destination_rebind import FakeSheets, setup

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.operator_clients import OperatorClientStore, OperatorProvisioningStore
from job_scout.operator_provisioning import ProvisioningFailure, process_request
from job_scout.storage.sqlite import SQLiteRepository


def create_payload():
    return {
        "client_name": "Fixture",
        "criteria": {"role_titles": ["Backend Engineer"], "country": "US", "work_modes": ["remote"]},
        "daily_limit": 250, "delivery_mode": "review", "timezone": "UTC",
    }


def isolated(tmp_path):
    repo = SQLiteRepository(tmp_path / "fixture.sqlite")
    sheets = FakeSheets()
    payload = create_payload()
    payload["sheet"] = {"url": "oldfixture", "tab": "Jobs", "column_mapping": {
        "Job Title": "Role", "Company Name": "Company", "Job Link": "URL", "Batch ID": "Batch"}}
    process_request(repo, request_id=str(uuid4()), operation="create_client", payload=payload, gateway=sheets)
    client = OperatorClientStore(repo).list()[0]
    dest = ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id)
    from job_scout.delivery_profiles import delivery_profile_control_id
    from job_scout.operator_clients import sheet_binding_sha256
    profile_id = delivery_profile_control_id(client.client_id, client.destination_id)
    binding = sheet_binding_sha256(profile_id, dest.config_sha256, dest.updated_at.isoformat(), dest.status)
    return repo, sheets, client, dest, {"profile_id": profile_id, "expected_binding_sha256": binding,
        "sheet": {**payload["sheet"], "url": "newfixture"}}


def update(repo, sheets, payload, request_id=None):
    return process_request(repo, request_id=request_id or str(uuid4()), operation="update_sheet",
                           payload=payload, gateway=sheets)


class UpdateSheetTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED": "true", "JOBSIFT_NEON_TRANSFER_GUARD": "true", "TURSO_DATABASE_URL": "", "TURSO_AUTH_TOKEN": ""}))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS denied")))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("network denied")))

    def test_update_keeps_profile_history_and_completed_replay(self):
        repo, sheets, client, old, payload = isolated(self.tmp_path)
        profile = ClientDeliveryProfileStore(repo).get(client.client_id, client.destination_id)
        with repo.connect() as con:
            con.execute("INSERT INTO destination_observed_links "
                        "(client_id,destination,normalized_url,first_observed_at) VALUES (?,?,?,?)",
                        (client.client_id, old.logical_uri, "https://example.invalid/old", datetime.now(UTC).isoformat()))
        request_id = str(uuid4())
        result = update(repo, sheets, payload, request_id)
        assert result["changed"] is True
        new = ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id)
        assert new.spreadsheet_id == "newfixture" and new.logical_uri == old.logical_uri
        assert new.config_sha256 != old.config_sha256
        assert ClientDeliveryProfileStore(repo).get(client.client_id, client.destination_id) == profile
        assert OperatorClientStore(repo).list() == (client,)
        with repo.connect() as con:
            history = con.execute("SELECT normalized_url FROM destination_observed_links WHERE client_id=? AND destination=?",
                                  (client.client_id, old.logical_uri)).fetchall()
        assert [r["normalized_url"] for r in history] == ["https://example.invalid/old"]
        assert not sheets.appends
        def forbidden(*args):
            raise AssertionError("completed replay made Sheet request")
        self.enterContext(patch.object(sheets, "sheet_metadata", forbidden))
        assert update(repo, sheets, payload, request_id) == result
        with self.assertRaisesRegex(ProvisioningFailure, "registration changed"):
            update(repo, sheets, payload)
        receipt = OperatorProvisioningStore(repo).get(request_id)
        assert receipt.state == "completed" and receipt.payload == {} and receipt.result == result
        assert "newfixture" not in str(receipt.result)


    def test_same_config_does_not_invalidate_binding(self):
        repo, sheets, client, old, payload = isolated(self.tmp_path)
        payload["sheet"]["url"] = "oldfixture"
        result = update(repo, sheets, payload)
        assert result == {"profile_id": payload["profile_id"], "sheet_status": "ready",
                          "binding_sha256": payload["expected_binding_sha256"], "changed": False}
        assert ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id) == old
        assert not sheets.appends


    def test_binding_rechecked_after_external_verification(self):
        repo, sheets, client, old, payload = isolated(self.tmp_path)
        original = sheets.read_rows
        def race(spreadsheet_id, tab):
            rows = original(spreadsheet_id, tab)
            if spreadsheet_id == "newfixture":
                ClientSheetDestinationStore(repo).register_google_sheet(
                    client_id=client.client_id, destination_id=client.destination_id, display_name=old.display_name,
                    spreadsheet="oldfixture", tab_name="Jobs", column_mapping=old.column_mapping,
                    gateway=FakeSheets())
            return rows
        self.enterContext(patch.object(sheets, "read_rows", race))
        with self.assertRaisesRegex(ProvisioningFailure, "registration changed"):
            update(repo, sheets, payload)
        assert ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id).spreadsheet_id == "oldfixture"
        assert not sheets.appends


    def test_lost_request_lease_does_not_fail_successor(self):
        repo, sheets, client, old, payload = isolated(self.tmp_path)
        request_id = str(uuid4())
        original = sheets.read_rows
        def race(spreadsheet_id, tab):
            rows = original(spreadsheet_id, tab)
            with repo.connect() as con:
                con.execute("UPDATE operator_provisioning_requests SET updated_at=? WHERE request_id=?",
                            ((datetime.now(UTC) + timedelta(seconds=1)).isoformat(), request_id))
            return rows
        self.enterContext(patch.object(sheets, "read_rows", race))
        with self.assertRaisesRegex(ProvisioningFailure, "request changed"):
            update(repo, sheets, payload, request_id)
        assert OperatorProvisioningStore(repo).get(request_id).state == "running"
        assert ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id) == old


    def test_unmanaged_unknown_id_held_before_gateway(self):
        repo, sheets, _client, _old, payload = isolated(self.tmp_path)
        payload["profile_id"] = "0" * 16
        self.enterContext(patch.object(sheets, "sheet_metadata", side_effect=AssertionError("unknown profile queried Sheet")))
        with self.assertRaises(ProvisioningFailure):
            update(repo, sheets, payload)


    def test_existing_journal_guard_integrated(self):
        # Actual lost append fixture + operator registration for precisely the same profile.
        repo = SQLiteRepository(self.tmp_path / "fixture.sqlite")
        sheets = FakeSheets()
        old, batch, journal = setup(repo, sheets)
        from job_scout.delivery_profiles import ClientDeliveryProfile, delivery_profile_control_id
        from job_scout.operator_clients import sheet_binding_sha256
        from job_scout.operator_provisioning import CriteriaPayload, _search_brief
        from job_scout.orchestration.daily_batch import finalize_daily_batch
        from job_scout.storage.daily_batches import DailyBatchStore
        now = datetime.now(UTC)
        OperatorClientStore(repo).upsert(client_id=old.client_id, display_name="Fixture",
            destination_id=old.destination_id, destination_name="Fixture", sourcing_plan_id="fixture-plan",
            brief=_search_brief(old.client_id, CriteriaPayload.model_validate(create_payload()["criteria"])))
        profiles = ClientDeliveryProfileStore(repo)
        with repo.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            profiles.write_prepared(con, ClientDeliveryProfile(client_id=old.client_id, destination_id=old.destination_id,
                sourcing_plan_id="fixture-plan", daily_quota=250, status="active", delivery_mode="review",
                timezone="UTC", created_at=now, updated_at=now))
        handle = delivery_profile_control_id(old.client_id, old.destination_id)
        payload = {"profile_id": handle, "expected_binding_sha256": sheet_binding_sha256(handle, old.config_sha256,
            old.updated_at.isoformat(), old.status), "sheet": {"url":"newfixture", "tab":"Jobs", "column_mapping":old.column_mapping}}
        with self.assertRaises(ProvisioningFailure):
            update(repo, sheets, payload)
        assert DailyBatchStore(repo).export_journal(batch.batch_id) == journal
        assert ClientSheetDestinationStore(repo).get(old.client_id, old.destination_id) == old
        assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheets).status == "delivered"
        assert update(repo, sheets, payload)["changed"]
        assert sheets.appends == ["oldfixture"]

    def test_snapshot_binding_only_in_encrypted_owner_payload(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        from job_scout.operator_snapshot import snapshot
        repo, _sheets, _client, _old, payload = isolated(self.tmp_path)
        with patch.dict(os.environ, {"JOBSIFT_PROVISIONING_KEY": "A" * 43}):
            result = snapshot(repo)
        assert payload["expected_binding_sha256"] not in json.dumps(result)
        version, iv, ciphertext, tag = result["profiles"][0]["sheet_ciphertext"].split(".")
        def decode(value):
            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        value = json.loads(AESGCM(bytes(32)).decrypt(decode(iv), decode(ciphertext) + decode(tag), None))
        assert version == "v1" and value["profile_id"] == payload["profile_id"]
        assert value["binding_sha256"] == payload["expected_binding_sha256"]
        assert value["sheet_url"].endswith("/oldfixture/edit#gid=1")

    def test_cross_workbook_update_holds_existing_review_child(self):
        from job_scout.delivery_profiles import delivery_profile_control_id
        from job_scout.domain.review_preview import REVIEW_CLIENTS
        from job_scout.operator_clients import sheet_binding_sha256
        from job_scout.operator_provisioning import CriteriaPayload, _search_brief
        repo = SQLiteRepository(self.tmp_path / "review.sqlite")
        sheets = FakeSheets()
        class ReviewSheets(FakeSheets):
            def sheet_metadata(self, spreadsheet_id):
                return [{"sheet_id": 1, "title":"Jobs"}, {"sheet_id": 9, "title":"Needs Review"}]
            def read_rows(self, spreadsheet_id, tab):
                if tab == "Needs Review":
                    return [["Job Link", "Job Title", "Company Name", "Review Disposition"]]
                return super().read_rows(spreadsheet_id, tab)
        gateway = ReviewSheets()
        from job_scout.storage.daily_batches import DailyBatchStore
        DailyBatchStore(repo)
        client_id = min(REVIEW_CLIENTS)
        store = ClientSheetDestinationStore(repo)
        mapping = {"Job Title":"Role", "Company Name":"Company", "Job Link":"URL"}
        old = store.register_google_sheet(client_id=client_id, destination_id="jobs", display_name="Fixture",
            spreadsheet="oldfixture", tab_name="Jobs", column_mapping=mapping, gateway=gateway)
        store.register_google_sheet(client_id=client_id, destination_id="review", display_name="Fixture Review",
            spreadsheet="oldfixture", tab_name="Needs Review", purpose="needs_review",
            preview_of_destination_id="jobs", column_mapping={field:field for field in
                ("Job Link", "Job Title", "Company Name", "Review Disposition")}, gateway=gateway)
        OperatorClientStore(repo).upsert(client_id=client_id, display_name="Fixture", destination_id="jobs",
            destination_name="Fixture", sourcing_plan_id="fixture-plan",
            brief=_search_brief(client_id, CriteriaPayload.model_validate(create_payload()["criteria"])))
        ClientDeliveryProfileStore(repo).upsert(client_id=client_id, destination_id="jobs", sourcing_plan_id="fixture-plan",
            daily_quota=250, status="paused", delivery_mode="review", timezone="UTC")
        profile_id = delivery_profile_control_id(client_id, "jobs")
        payload = {"profile_id":profile_id, "expected_binding_sha256":sheet_binding_sha256(profile_id, old.config_sha256,
            old.updated_at.isoformat(), old.status), "sheet":{"url":"newfixture", "tab":"Jobs", "column_mapping":mapping}}
        with self.assertRaisesRegex(ProvisioningFailure, "Review tab"):
            update(repo, sheets, payload)
        assert store.get(client_id, "jobs") == old
        assert store.get(client_id, "review", purpose="needs_review").spreadsheet_id == "oldfixture"

    def test_claim_takeover_does_not_adopt_successor_lease(self):
        from contextlib import contextmanager

        repo, sheets, client, old, payload = isolated(self.tmp_path)
        request_id = str(uuid4())
        store = OperatorProvisioningStore(repo)
        store.create(request_id=request_id, operation="update_sheet", payload=payload)
        original_connect = repo.connect
        takeover = []

        class Connection:
            claimed = False

            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def execute(self, sql, params=()):
                result = self.inner.execute(sql, params)
                if "SET state='running'" in sql and result.rowcount == 1:
                    self.claimed = True
                return result

        @contextmanager
        def connect():
            with original_connect() as connection:
                wrapper = Connection(connection)
                yield wrapper
            if wrapper.claimed and not takeover:
                takeover.append(None)
                takeover[0] = store.claim(request_id, now=datetime.now(UTC) + timedelta(minutes=16))

        with (
            patch.object(repo, "connect", connect),
            patch.object(sheets, "sheet_metadata", side_effect=AssertionError("stale worker read Sheet")) as gateway,
        ):
            with self.assertRaisesRegex(ProvisioningFailure, "request changed"):
                update(repo, sheets, payload, request_id)
            gateway.assert_not_called()
        assert len(takeover) == 1 and takeover[0] is not None
        assert store.get(request_id) == takeover[0]
        assert store.get(request_id).state == "running"
        assert ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id) == old

    def test_legacy_claim_and_completed_replay_contract(self):
        repo = SQLiteRepository(self.tmp_path / "legacy.sqlite")
        store = OperatorProvisioningStore(repo)
        request_id = str(uuid4())
        store.create(request_id=request_id, operation="inspect_sheet", payload={"tab": "Jobs"})
        now = datetime.now(UTC)
        claimed = store.claim(request_id, now=now)
        assert claimed.state == "running" and claimed.updated_at == now and claimed.payload == {}
        assert claimed == store.get(request_id)
        with self.assertRaisesRegex(ValueError, "already running"):
            store.claim(request_id, now=now + timedelta(minutes=10))
        recovered = store.claim(request_id, now=now + timedelta(minutes=16))
        assert recovered.updated_at == now + timedelta(minutes=16)
        failed = store.fail(request_id, code="SHEET_NOT_READY", message="Fixture tab missing")
        assert failed.state == "failed"
        retry = store.claim(request_id)
        assert retry.state == "running" and retry.error_code is None
        completed = store.complete(request_id, {"tabs": ["Jobs"]})
        assert store.claim(request_id) == completed


    def test_new_worker_default_off_and_hosted_admission_hold(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from job_scout.operator_provisioning import main
        repo, sheets, client, old, payload = isolated(self.tmp_path)
        request_id = str(uuid4())
        control_id = str(uuid4())
        file = self.tmp_path / "synthetic-payload.json"
        file.write_text(json.dumps({"operation":"update_sheet", "request_id":request_id,
            "control_request_id":control_id, "payload":payload}))
        env = {"JOBSIFT_PROVISION_OPERATION":"update_sheet", "JOBSIFT_PROVISION_REQUEST_ID":request_id,
            "JOBSIFT_CONTROL_REQUEST_ID":control_id, "JOBSIFT_PROVISION_PAYLOAD_FILE":str(file),
            "JOBSIFT_PERSISTENCE_BACKEND":"postgres", "NEON_DATABASE_URL":"forbidden-fixture"}
        for enabled, guard, expected in [("", "true", "SHEET_UPDATE_HELD"),
                ("true", "false", "SHEET_UPDATE_HELD"), ("true", "true", "SHEET_UPDATE_ADMISSION_HELD")]:
            with patch.dict(os.environ, {**env,"JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED":enabled,
                    "JOBSIFT_NEON_TRANSFER_GUARD":guard}), patch("job_scout.operator_provisioning.create_repository") as factory, \
                    patch("job_scout.operator_provisioning.GoogleSheetsGateway") as gateway, \
                    patch("job_scout.operator_provisioning._read_payload") as read_payload, redirect_stdout(StringIO()) as captured:
                with self.assertRaises(SystemExit): main()
                factory.assert_not_called()
                gateway.assert_not_called()
                read_payload.assert_not_called()
                assert expected in captured.getvalue()
                assert "forbidden-fixture" not in captured.getvalue() and "newfixture" not in captured.getvalue()
        for outer in ("create_client", "inspect_sheet", "health_check"):
            with patch.dict(os.environ, {**env, "JOBSIFT_PROVISION_OPERATION":outer}), \
                    patch("job_scout.operator_provisioning.create_repository") as factory, \
                    patch("job_scout.operator_provisioning.GoogleSheetsGateway") as gateway, \
                    patch("job_scout.operator_provisioning._read_payload") as read_payload, \
                    patch("job_scout.operator_provisioning.health_check") as health, redirect_stdout(StringIO()) as captured:
                with self.assertRaises(SystemExit): main()
                factory.assert_not_called()
                gateway.assert_not_called()
                read_payload.assert_not_called()
                health.assert_not_called()
                assert "PROVISIONING_ADMISSION_HELD" in captured.getvalue()
        with (
            patch.dict(os.environ, {"JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED":"false"}),
            self.assertRaisesRegex(ProvisioningFailure,"not enabled"),
        ):
            update(repo, sheets, payload, request_id)
        assert OperatorProvisioningStore(repo).get(request_id) is None
        with self.assertRaisesRegex(ProvisioningFailure,"admission is held"):
            update(object(), sheets, payload, request_id)
        assert ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id) == old

    def test_encrypted_update_envelope_is_bound_to_exact_identity(self):
        from job_scout.operator_provisioning import _validated_update_envelope
        _repo, _sheets, _client, _old, payload = isolated(self.tmp_path)
        request_id, control_id = str(uuid4()), str(uuid4())
        envelope = {"operation":"update_sheet", "request_id":request_id, "control_request_id":control_id, "payload":payload}
        assert _validated_update_envelope(envelope, request_id, control_id) == payload
        for replacement in ({"request_id":str(uuid4())},{"control_request_id":str(uuid4())},{"operation":"create_client"},{"extra":True}):
            with self.assertRaisesRegex(ProvisioningFailure,"did not match"):
                _validated_update_envelope({**envelope, **replacement}, request_id, control_id)
