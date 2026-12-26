import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict
from job_scout.manual_test_registration import register_paused_test_client
from job_scout.operator_clients import OperatorProvisioningStore, provisioning_payload_sha256
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class Sheet:
    rows = [["Job Title", "Company Name", "Job Link"]]
    sheet_id = 17

    def sheet_metadata(self, file_id):
        assert file_id == "test-workbook"
        return [{"title": "Jobs", "sheet_id": self.sheet_id}]

    def read_rows(self, file_id, tab):
        assert (file_id, tab) == ("test-workbook", "Jobs")
        return self.rows


class ManualPausedRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "test.sqlite"
        repo = SQLiteRepository(path)
        ClientSheetDestinationStore(repo)
        ClientDeliveryProfileStore(repo)
        OperatorProvisioningStore(repo)
        DailyBatchStore(repo)
        self.repo = SQLiteRepository(path, initialized_only=True)
        self.sheet = Sheet()
        self.request = {
            "request_id": "eeb9dc04-ef50-46ee-8e07-fa0f854cca94",
            "operation": "register_paused_test_client",
            "sheet_id": 17,
            "excluded_workbook": "old-workbook",
            "payload": {
                "client_name": "Synthetic Test",
                "criteria": {"role_titles": ["Software Engineer"], "country": "US",
                             "work_modes": ["remote"], "freshness_hours": 72},
                "daily_limit": 1, "delivery_mode": "review", "timezone": "Africa/Lagos",
                "sheet": {"url": "test-workbook", "tab": "Jobs",
                          "column_mapping": {name: name for name in Sheet.rows[0]}},
            },
        }

    def run_request(self, request=None, digest=None):
        request = self.request if request is None else request
        return register_paused_test_client(
            self.repo, private_request=request,
            expected_request_sha256=provisioning_payload_sha256(request) if digest is None else digest,
            gateway=self.sheet,
        )

    def counts(self):
        with self.repo.connect() as connection:
            return [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
                "operator_clients", "client_sheet_destinations", "client_delivery_profiles",
                "operator_provisioning_requests", "exports", "group_deliveries", "daily_batches",
            )]

    def test_register_once_paused_and_replay_rejected(self):
        receipt = self.run_request()
        self.assertEqual(receipt["status"], "paused")
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])
        with self.repo.connect() as connection:
            profile = connection.execute("SELECT * FROM client_delivery_profiles").fetchone()
            self.assertTrue(profile["client_id"].startswith("manual-test-"))
            self.assertEqual((profile["status"], profile["delivery_mode"], profile["daily_quota"]),
                             ("paused", "review", 1))
            row = connection.execute("SELECT payload_json,state FROM operator_provisioning_requests").fetchone()
            self.assertEqual((row["payload_json"], row["state"]), ("{}", "completed"))
        with self.assertRaises(BatchConflict):
            self.run_request()
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])

    def test_rollback_on_profile_failure(self):
        with patch.object(ClientDeliveryProfileStore, "write_prepared", side_effect=BatchConflict("failure")):
            with self.assertRaises(BatchConflict):
                self.run_request()
        self.assertEqual(self.counts(), [0] * 7)

    def test_held_on_mismatch_nonempty_and_wrong_sheet(self):
        with self.assertRaises(BatchConflict):
            self.run_request(digest="0" * 64)
        changed = deepcopy(self.request)
        changed["excluded_workbook"] = "test-workbook"
        with self.assertRaises(BatchConflict):
            self.run_request(changed)
        changed = deepcopy(self.request)
        changed["payload"]["delivery_mode"] = "auto"
        with self.assertRaises(BatchConflict):
            self.run_request(changed)
        self.sheet.sheet_id = 18
        with self.assertRaises(BatchConflict):
            self.run_request()
        self.sheet.sheet_id = 17
        self.sheet.rows = [*Sheet.rows, ["existing job"]]
        with self.assertRaises(BatchConflict):
            self.run_request()
        self.assertEqual(self.counts(), [0] * 7)

    def test_conflicting_workbook_and_new_request_are_held(self):
        self.run_request()
        changed = deepcopy(self.request)
        changed["request_id"] = "eeb9dc04-ef50-46ee-8e07-fa0f854cca95"
        with self.assertRaises(BatchConflict):
            self.run_request(changed)
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])
