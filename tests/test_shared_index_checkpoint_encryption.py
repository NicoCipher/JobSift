"""Offline checkpoint confidentiality and integrity with independent local keys."""
import os
import unittest
from datetime import UTC, datetime

from cryptography.exceptions import InvalidTag

from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import _encode, _initial
from job_scout.storage.shared_quota_v2_preview import CursorImage
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE


class CheckpointEncryptionTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2026, 12, 27, 10, tzinfo=UTC)
        self.rows = (CursorImage(SHARED_INDEX_QUOTA_SOURCE, "__state__",
                                _encode(_initial(now)), 0, 1, now.isoformat()),)
        self.bind = {"key": os.urandom(32), "repository_id": "123",
                     "ref": "refs/heads/jobsift-index-quota-ledger", "parent": "a" * 40}

    def test_round_trip_and_distinct_nonce(self):
        first = seal_counter_checkpoint(self.rows, **self.bind)
        second = seal_counter_checkpoint(self.rows, **self.bind)
        self.assertNotEqual(first, second)
        self.assertEqual(open_counter_checkpoint(first, **self.bind), self.rows)

    def test_wrong_parent_repository_key_or_modified_bytes_held(self):
        ciphertext = seal_counter_checkpoint(self.rows, **self.bind)
        for changed in ({"key": os.urandom(32)}, {"repository_id": "124"}, {"parent": "b" * 40}):
            with self.subTest(field=tuple(changed)), self.assertRaises(InvalidTag):
                open_counter_checkpoint(ciphertext, **{**self.bind, **changed})
        with self.assertRaises(InvalidTag):
            open_counter_checkpoint(ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]), **self.bind)

    def test_wrong_ref_and_short_data_held(self):
        ciphertext = seal_counter_checkpoint(self.rows, **self.bind)
        with self.assertRaises(ValueError):
            open_counter_checkpoint(ciphertext, **{**self.bind, "ref": "refs/heads/main"})
        with self.assertRaises(ValueError):
            open_counter_checkpoint(b"x", **self.bind)


if __name__ == "__main__":
    unittest.main()
