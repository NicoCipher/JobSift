"""Counter-only portable checkpoint; no network, credentials or live database."""
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_counter_snapshot import (
    MAX_COUNTER_CHECKPOINT_BYTES,
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    RunScope,
    SharedIndexQuota,
    _encode,
    _initial,
)
from job_scout.storage.shared_quota_v2_preview import CursorImage
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore

NOW = datetime(2026, 12, 27, 10, tzinfo=UTC)


class CounterCheckpointTests(unittest.TestCase):
    def rows(self):
        run = NOW.date().isoformat() + ":" + str(uuid4())
        token, pending = str(uuid4()), str(uuid4())
        state = _initial(NOW)
        state.update(hcl_requests=1, pegel_requests=1, pegel_pending=2,
                     pending_attempts=1, day_pending_attempts=1)
        def row(key, value, page=0, pages=1):
            return CursorImage(SHARED_INDEX_QUOTA_SOURCE, key, _encode(value),
                               page, pages, NOW.isoformat())
        return (
            row("__state__", state),
            row("__bootstrap__", {"day": NOW.date().isoformat(), "owner": run,
                                  "token": token, "ready": True}),
            row("run:" + run, {"record_cap": 2, "request_cap": 2,
                               "attempts": [[token, "headcountlabs", 0, 0, True],
                                            [pending, "pegel", 2, None, False]]}, 1, 41),
        )

    def test_canonical_roundtrip_and_order(self):
        rows = self.rows()
        raw = encode_counter_checkpoint(rows)
        self.assertEqual(raw, encode_counter_checkpoint(tuple(reversed(rows))))
        self.assertEqual(set(rows), set(decode_counter_checkpoint(raw)))
        self.assertLess(len(raw), 1024)

    def test_existing_quota_can_resume_from_portable_checkpoint(self):
        with tempfile.TemporaryDirectory() as root:
            first = SourceDiscoveryStore(create_repository(Path(root) / "first.db"))
            second = SourceDiscoveryStore(create_repository(Path(root) / "second.db"))
            floor = ProviderFloor(NOW.date().isoformat(), NOW.strftime("%Y-%m"), 0, 0)
            run = RunScope(NOW.date().isoformat() + ":" + str(uuid4()), 2, 3)
            guard = SharedIndexQuota(first, clock=lambda: NOW)
            boot = guard.reserve(run, ordinal=0, source="headcountlabs", max_records=0,
                                 floor=floor, bootstrap=True, require_bootstrapped=True)
            self.assertIsNotNone(boot)
            self.assertTrue(guard.settle(boot, actual_records=0, floor=floor))
            pending = guard.reserve(run, ordinal=1, source="pegel", max_records=2,
                                    floor=floor, require_bootstrapped=True)
            self.assertIsNotNone(pending)
            with first.repository.connect() as conn:
                rows = tuple(CursorImage(*tuple(row)) for row in conn.execute(
                    "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at "
                    "FROM source_discovery_cursors WHERE discovery_source=?",
                    (SHARED_INDEX_QUOTA_SOURCE,)).fetchall())
            with second.repository.connect() as conn:
                for row in decode_counter_checkpoint(encode_counter_checkpoint(rows)):
                    conn.execute("INSERT INTO source_discovery_cursors "
                                 "(discovery_source,query_id,crawl_id,page,pages,updated_at) "
                                 "VALUES (?,?,?,?,?,?)",
                                 (row.discovery_source,row.query_id,row.crawl_id,
                                  row.page,row.pages,row.updated_at))
            restored = SharedIndexQuota(second, clock=lambda: NOW)
            self.assertEqual(guard.diagnostics(), restored.diagnostics())
            self.assertIsNone(restored.reserve(run, ordinal=1, source="pegel", max_records=2,
                                               floor=floor, require_bootstrapped=True))
            self.assertIsNone(restored.reserve(run, ordinal=2, source="pegel", max_records=1,
                                               floor=floor, require_bootstrapped=True))
            self.assertTrue(restored.settle(pending, actual_records=1, floor=floor))
            self.assertEqual(restored.diagnostics()["pegel_confirmed"], 1)
            self.assertEqual(restored.diagnostics()["pending_attempts"], 0)

    def test_prior_day_settlement_holds_without_reconciled_lineage(self):
        with tempfile.TemporaryDirectory() as root:
            store = SourceDiscoveryStore(create_repository(Path(root) / "quota.db"))
            now = [NOW]
            guard = SharedIndexQuota(store, clock=lambda: now[0])
            def floor():
                return ProviderFloor(now[0].date().isoformat(), now[0].strftime("%Y-%m"), 0, 0)
            run = RunScope(NOW.date().isoformat() + ":" + str(uuid4()), 2, 3)
            boot = guard.reserve(run, ordinal=0, source="headcountlabs", max_records=0,
                                 floor=floor(), bootstrap=True, require_bootstrapped=True)
            self.assertTrue(guard.settle(boot, actual_records=0, floor=floor()))
            pending = guard.reserve(run, ordinal=1, source="pegel", max_records=2,
                                    floor=floor(), require_bootstrapped=True)
            self.assertIsNotNone(pending)
            now[0] += timedelta(days=1)
            self.assertTrue(guard.settle(pending, actual_records=1, floor=floor()))
            with store.repository.connect() as conn:
                rows = tuple(CursorImage(*tuple(row)) for row in conn.execute(
                    "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at "
                    "FROM source_discovery_cursors WHERE discovery_source=?",
                    (SHARED_INDEX_QUOTA_SOURCE,)).fetchall())
            with self.assertRaisesRegex(ValueError, "incomplete current-day"):
                encode_counter_checkpoint(rows)

    def test_missing_pending_run_not_silently_reset(self):
        with self.assertRaises(ValueError):
            encode_counter_checkpoint(self.rows()[:2])

    def test_missing_settled_current_day_run_rejected(self):
        rows = self.rows()
        state = json.loads(rows[0].crawl_id)
        state["pegel_requests"] += 1
        changed = (replace(rows[0], crawl_id=_encode(state)), *rows[1:])
        with self.assertRaisesRegex(ValueError, "incomplete current-day"):
            encode_counter_checkpoint(changed)

    def test_other_namespace_not_exported(self):
        rows = self.rows()
        with self.assertRaises(ValueError):
            encode_counter_checkpoint(rows + (replace(rows[0], discovery_source="free-index:pegel"),))

    def test_malformed_and_oversize_rejected(self):
        raw = encode_counter_checkpoint(self.rows())
        data = json.loads(raw)
        for corrupt in (b" " + raw, b" " * (MAX_COUNTER_CHECKPOINT_BYTES + 1),
                        b'{"rows":[],"version":1,"version":1}',
                        _encode({**data,"version":2}).encode(),
                        _encode({**data,"job_link":"https://invalid.example/"}).encode()):
            with self.subTest(size=len(corrupt)), self.assertRaises(ValueError):
                decode_counter_checkpoint(corrupt)


if __name__ == "__main__":
    unittest.main()
