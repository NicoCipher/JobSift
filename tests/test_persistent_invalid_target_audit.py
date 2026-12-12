import json
from zipfile import ZipFile

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.audit_persistent_invalid_targets import repeated_invalid_targets


def artifact(tmp_path, archive_name, run, statuses):
    path = tmp_path / f"{archive_name}.zip"
    with ZipFile(path, "w") as file:
        file.writestr(
            "report.json",
            json.dumps({"coverage": {"observed": {"run_id": run, "targets": [
                {"source": source, "target_identity": board, "status": status}
                for source, board, status in statuses
            ]}}}),
        )
    return path


class PersistentInvalidTargetAuditTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp_path = Path(scratch.name)

    def test_persistent_evidence_excludes_transient_missing_and_recovered_targets(self):
        tmp_path = self.tmp_path
        invalid = "invalid_target"
        repeated = ("ashby", "known-board", invalid)
        paths = [
            artifact(tmp_path, "first", "r1", [repeated, ("lever", "old", invalid), ("greenhouse", "other", invalid)]),
            artifact(tmp_path, "second", "r2", [repeated, ("lever", "old", "rate_limited")]),
            artifact(tmp_path, "third", "r3", [repeated, ("lever", "old", invalid), ("greenhouse", "other", "success")]),
        ]
        assert repeated_invalid_targets(paths) == {
            "runs_checked": 3,
            "invalid_across_all_runs": 1,
            "counts_by_source": {"ashby": 1},
            "review_queue": [{"source": "ashby", "target_identity": "known-board", "action": "verify_at_employer"}],
        }


    def test_same_run_cannot_be_counted_multiple_times(self):
        tmp_path = self.tmp_path
        paths = [artifact(tmp_path, f"copy{i}", "one-run", [("lever", "old", "invalid_target")]) for i in range(3)]
        with self.assertRaisesRegex(ValueError, "Repeated inventory run"):
            repeated_invalid_targets(paths)
