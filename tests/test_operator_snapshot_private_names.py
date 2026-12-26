"""Actual disposable snapshot transport for newly registered paused clients."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import SearchBrief
from job_scout.operator_clients import OperatorClientStore
from job_scout.operator_snapshot import snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class Sheet:
    def sheet_metadata(self, _file):
        return [{"title": "Sheet1", "sheet_id": 7}]

    def read_rows(self, _file, _tab):
        return [["Job Title", "Company Name", "Job Link"]]


class PrivateManagedLabelsTest(unittest.TestCase):
    def test_paused_managed_names_only_in_private_envelope(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "snapshot.sqlite"
            repo = SQLiteRepository(path)
            destination = ClientSheetDestinationStore(repo).register_google_sheet(
                client_id="fixture-only", destination_id="jobs", display_name="Private destination",
                spreadsheet="synthetic-private-file", tab_name="Sheet1",
                column_mapping={value: value for value in Sheet().read_rows("", "")[0]},
                gateway=Sheet(),
            )
            ClientDeliveryProfileStore(repo).upsert(
                client_id="fixture-only", destination_id=destination.destination_id,
                sourcing_plan_id="fixture-only-plan", daily_quota=1, status="paused",
                delivery_mode="review", timezone="Africa/Lagos",
            )
            OperatorClientStore(repo).upsert(
                client_id="fixture-only", display_name="Private client label", destination_id="jobs",
                destination_name="Private destination", sourcing_plan_id="fixture-only-plan",
                brief=SearchBrief(client_id="fixture-only", target_roles=["Software Engineer"]),
            )
            DailyBatchStore(repo)
            readonly = SQLiteRepository(path, initialized_only=True)
            before = path.read_bytes()
            for key in ("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", ""):
                with self.subTest(key_present=bool(key)), patch.dict(
                    "os.environ", {"JOBSIFT_PROVISIONING_KEY": key}
                ):
                    state = snapshot(readonly)
                    row = state["profiles"][0]
                    self.assertEqual((row["profile_status"], row["delivery_mode"], row["daily_quota"]),
                                     ("paused", "review", 1))
                    self.assertTrue(row["operator_managed"])
                    self.assertTrue(row["private_labels"])
                    self.assertIsNone(row["client_name"])
                    self.assertIsNone(row["destination_name"])
                    public = json.dumps(state)
                    for private in ("Private client label", "Private destination", "synthetic-private-file"):
                        self.assertNotIn(private, public)
                    if key:
                        version, iv, body, tag = row["sheet_ciphertext"].split(".")
                        self.assertEqual(version, "v1")

                        def decode(value):
                            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

                        private = json.loads(AESGCM(bytes(32)).decrypt(decode(iv), decode(body) + decode(tag), None))
                        self.assertEqual(private["profile_id"], row["profile_id"])
                        self.assertEqual(private["client_name"], "Private client label")
                        self.assertEqual(private["destination_name"], "Private destination")
                    else:
                        self.assertIsNone(row["sheet_ciphertext"])
                    self.assertEqual(path.read_bytes(), before)
