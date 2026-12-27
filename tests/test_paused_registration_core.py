"""Disposable integration coverage of the common paused registration writer."""
import json
import tempfile
import unittest
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pydantic import ValidationError

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    DELIVERY_FIELDS_V2,
    ClientSheetDestinationStore,
)
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict
from job_scout.operator_clients import OperatorProvisioningStore, provisioning_payload_sha256
from job_scout.operator_provisioning import (
    _client_id,
    process_request,
    register_prepared_paused_client,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class PreparedSheet:
    def sheet_metadata(self, file):
        assert file == "synthetic-sheet"
        return [{"sheet_id": 4, "title": "Sheet1"}]

    def read_rows(self, file, tab):
        assert (file, tab) == ("synthetic-sheet", "Sheet1")
        return [list(DELIVERY_FIELDS)]


class TracedRepo:
    initialized_only = True

    def __init__(self, repository):
        self.repository = repository
        self.sql = []

    @contextmanager
    def connect(self):
        with self.repository.connect() as connection:
            class Guard:
                def execute(_, sql, params=()):
                    self.sql.append(sql)
                    assert not sql.strip().upper().startswith(("CREATE", "ALTER", "DROP"))
                    return connection.execute(sql, params)

                def executescript(_, _script):
                    raise AssertionError("runtime schema initialization must not execute")
            yield Guard()


class PausedRegistrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite"
        self.raw = SQLiteRepository(self.path)
        ClientSheetDestinationStore(self.raw)
        ClientDeliveryProfileStore(self.raw)
        OperatorProvisioningStore(self.raw)
        DailyBatchStore(self.raw)
        self.repo = TracedRepo(SQLiteRepository(self.path, initialized_only=True))
        self.payload = {
            "client_name": "Synthetic new customer",
            "criteria": {"role_titles": ["Software Engineer"], "country": "US", "work_modes": ["remote"]},
            "daily_limit": 1, "delivery_mode": "review", "timezone": "Africa/Lagos",
            "sheet": {"url": "synthetic-sheet", "tab": "Sheet1",
                      "column_mapping": {name: name for name in DELIVERY_FIELDS}},
        }
        self.request_id = str(uuid4())
        self.prepared = self.prepare(self.request_id)
        self.request = self.request_for(self.prepared, self.request_id)

    def prepare(self, request_id):
        return ClientSheetDestinationStore(self.raw, initialize=False).prepare_google_sheet(
            client_id=_client_id(self.payload["client_name"], request_id), destination_id="jobs",
            display_name=self.payload["client_name"] + " Jobs", spreadsheet="synthetic-sheet",
            tab_name="Sheet1", column_mapping=self.payload["sheet"]["column_mapping"],
            gateway=PreparedSheet(),
        )

    def request_for(self, destination, request_id):
        return {
            "request_id": request_id, "operation": "create_client", "profile_status": "paused",
            "sheet_id": destination.sheet_id, "header_sha256": destination.header_sha256,
            "payload": deepcopy(self.payload),
        }

    def register(self, request=None, prepared=None, digest=None):
        request = self.request if request is None else request
        return register_prepared_paused_client(
            self.repo, private_request=request, prepared=self.prepared if prepared is None else prepared,
            expected_request_sha256=provisioning_payload_sha256(request) if digest is None else digest,
        )

    def counts(self):
        with self.raw.connect() as connection:
            return [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
                "operator_clients", "client_sheet_destinations", "client_delivery_profiles",
                "operator_provisioning_requests", "exports", "group_deliveries", "daily_batches",
            )]

    def test_exact_paused_registration_and_replay_no_ddl_or_delivery(self):
        result = self.register()
        self.assertEqual((result["profile_status"], result["delivery_mode"], result["daily_limit"]),
                         ("paused", "review", 1))
        self.assertEqual(result["sheet_status"], "ready")
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])
        self.assertEqual(self.repo.sql.count("BEGIN IMMEDIATE"), 1)
        with self.raw.connect() as connection:
            receipt = connection.execute("SELECT * FROM operator_provisioning_requests").fetchone()
            self.assertEqual((receipt["operation"], receipt["state"], receipt["payload_json"]),
                             ("create_client", "completed", "{}"))
            self.assertEqual(receipt["request_sha256"], provisioning_payload_sha256(self.request))
            self.assertEqual(json.loads(receipt["result_json"]), result)
        with self.assertRaises(BatchConflict):
            self.register()
        changed = deepcopy(self.request)
        changed["payload"]["daily_limit"] = 2
        with self.assertRaises(BatchConflict):
            self.register(changed)
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])

    def test_exact_v2_header_hash_and_identity_mapping_never_register_as_v1(self):
        class V2Sheet(PreparedSheet):
            def read_rows(self, file, tab):
                assert (file, tab) == ("synthetic-sheet", "Sheet1")
                return [list(DELIVERY_FIELDS_V2)]

            read_table_rows = read_rows

        def prepare(mapping):
            return ClientSheetDestinationStore(self.raw, initialize=False).prepare_google_sheet(
                client_id=_client_id(self.payload["client_name"], self.request_id), destination_id="jobs",
                display_name=self.payload["client_name"] + " Jobs", spreadsheet="synthetic-sheet",
                tab_name="Sheet1", column_mapping=mapping, gateway=V2Sheet(),
            )

        partial = prepare(self.payload["sheet"]["column_mapping"])
        request = self.request_for(partial, self.request_id)
        with self.assertRaises(BatchConflict):
            self.register(request, prepared=partial)
        self.assertEqual(self.repo.sql, [])
        self.assertEqual(self.counts(), [0] * 7)
        self.payload["sheet"]["column_mapping"] = {field: field for field in DELIVERY_FIELDS_V2}
        exact = prepare(self.payload["sheet"]["column_mapping"])
        request = self.request_for(exact, self.request_id)
        wrong = deepcopy(request)
        wrong["header_sha256"] = self.prepared.header_sha256
        with self.assertRaises(BatchConflict):
            self.register(wrong, prepared=exact)
        result = self.register(request, prepared=exact)
        self.assertEqual((result["profile_status"], result["delivery_mode"], result["daily_limit"]),
                         ("paused", "review", 1))
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])
        with self.raw.connect() as connection:
            stored = connection.execute("SELECT header_json,column_mapping_json FROM client_sheet_destinations").fetchone()
        self.assertEqual(json.loads(stored["header_json"]), list(DELIVERY_FIELDS_V2))
        self.assertEqual(json.loads(stored["column_mapping_json"]), self.payload["sheet"]["column_mapping"])

    def test_unbound_or_active_request_rejected_before_database(self):
        for field, value in (("profile_status", "active"), ("sheet_id", 5),
                             ("header_sha256", "f" * 64), ("sheet_id", True)):
            changed = deepcopy(self.request)
            changed[field] = value
            with self.subTest(field=field, value=value), self.assertRaises((BatchConflict, ValidationError)):
                self.register(changed)
        changed = deepcopy(self.request)
        changed["payload"]["delivery_mode"] = "auto"
        with self.assertRaises(BatchConflict):
            self.register(changed)
        with self.assertRaises(BatchConflict):
            self.register(digest="0" * 64)
        with self.assertRaises(ValidationError):
            self.register(prepared=self.prepared.model_copy(update={"header": ("tampered",)}))
        self.assertEqual(self.repo.sql, [])
        self.assertEqual(self.counts(), [0] * 7)

    def test_old_physical_history_and_existing_registration_conflicts(self):
        with self.raw.connect() as connection:
            connection.execute(
                "INSERT INTO destination_observed_links (client_id,destination,normalized_url,first_observed_at)"
                " VALUES (?,?,?,?)",
                ("old-client", "gsheet://synthetic-sheet/Sheet1", "https://example.invalid/old",
                 "2026-12-01T00:00:00+00:00"),
            )
        with self.assertRaises(BatchConflict):
            self.register()
        self.assertEqual(self.counts(), [0] * 7)
        with self.raw.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM destination_observed_links").fetchone()[0], 1)
            connection.execute("DELETE FROM destination_observed_links")
        self.register()
        other_id = str(uuid4())
        other = self.prepare(other_id)
        with self.assertRaises(BatchConflict):
            self.register(request=self.request_for(other, other_id), prepared=other)
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])

    def test_legacy_same_workbook_renamed_tab_holds_without_guessing_numeric_identity(self):
        with self.raw.connect() as connection:
            connection.execute(
                "INSERT INTO destination_observed_links (client_id,destination,normalized_url,first_observed_at)"
                " VALUES (?,?,?,?)",
                ("old-client", "gsheet://synthetic-sheet/FormerName", "https://example.invalid/old",
                 "2026-12-01T00:00:00+00:00"),
            )
        with self.assertRaises(BatchConflict):
            self.register()
        self.assertEqual(self.counts(), [0] * 7)
        with self.raw.connect() as connection:
            connection.execute(
                "UPDATE destination_observed_links SET destination=?",
                ("gsheet://synthetic-sheet-other/FormerName",),
            )
        # Delimiter-bound exact workbook prefix must not block another file.
        self.assertEqual(self.register()["profile_status"], "paused")
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])

    def test_same_workbook_distinct_numeric_tab_not_a_collision(self):
        self.register()
        other_id = str(uuid4())
        other_payload = deepcopy(self.payload)
        other_payload["client_name"] = "Synthetic second customer"
        other_payload["sheet"]["tab"] = "Europe"

        class OtherSheet(PreparedSheet):
            def sheet_metadata(self, file):
                return [{"sheet_id": 4, "title": "Sheet1"}, {"sheet_id": 5, "title": "Europe"}]
            def read_rows(self, file, tab):
                assert tab == "Europe"
                return [list(DELIVERY_FIELDS)]

        other = ClientSheetDestinationStore(self.raw, initialize=False).prepare_google_sheet(
            client_id=_client_id(other_payload["client_name"], other_id), destination_id="jobs",
            display_name=other_payload["client_name"] + " Jobs", spreadsheet="synthetic-sheet",
            tab_name="Europe", column_mapping=other_payload["sheet"]["column_mapping"],
            gateway=OtherSheet(),
        )
        request = self.request_for(other, other_id)
        request["payload"] = other_payload
        self.assertEqual(self.register(request, other)["profile_status"], "paused")
        self.assertEqual(self.counts(), [2, 2, 2, 2, 0, 0, 0])

    def test_profile_failure_rolls_back_all_three_records_and_receipt(self):
        with (
            patch.object(ClientDeliveryProfileStore, "write_prepared", side_effect=BatchConflict("fixture failure")),
            self.assertRaises(BatchConflict),
        ):
            self.register()
        self.assertEqual(self.counts(), [0] * 7)

    def test_legacy_destination_schema_without_purpose(self):
        with self.raw.connect() as connection:
            connection.execute("DROP TABLE client_sheet_destinations")
            connection.execute("""CREATE TABLE client_sheet_destinations (
                client_id TEXT NOT NULL, destination_id TEXT NOT NULL, display_name TEXT NOT NULL,
                spreadsheet_id TEXT NOT NULL, sheet_id INTEGER NOT NULL, tab_name TEXT NOT NULL,
                header_json TEXT NOT NULL, header_sha256 TEXT NOT NULL, column_mapping_json TEXT NOT NULL,
                config_sha256 TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(client_id,destination_id), UNIQUE(spreadsheet_id,sheet_id)
            )""")
        self.assertEqual(self.register()["profile_status"], "paused")
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])

    def test_legacy_create_contract_still_active_and_unchanged(self):
        result = process_request(self.raw, request_id=self.request_id, operation="create_client",
                                 payload=self.payload, gateway=PreparedSheet())
        self.assertNotIn("profile_status", result)
        with self.raw.connect() as connection:
            profile = connection.execute("SELECT status FROM client_delivery_profiles").fetchone()
            self.assertEqual(profile["status"], "active")
        self.assertEqual(process_request(self.raw, request_id=self.request_id, operation="create_client",
                                         payload=self.payload, gateway=PreparedSheet()), result)
