"""Bounded real sterile subprocess supervision, no actual provider / database."""

import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from test_neon_shared_transfer_journal import EVIDENCE, NOW, SCHEDULE

from job_scout.neon_guarded_schedule import ConsumedScheduleReservation, ScheduleAdmissionHeld
from job_scout.neon_schedule_supervisor import supervise_schedule

WORKER = Path(__file__).with_name("fixtures") / "neon_supervisor_worker.py"
DSN = "postgresql://synthetic:fake@synthetic.invalid/fixture?sslmode=verify-full"


class ScheduleSupervisorTests(unittest.TestCase):
    def run_case(self, mode, *, admitted=True, seconds=10):
        expected = replace(SCHEDULE, operation_deadline=NOW + timedelta(seconds=seconds))
        receipt = ConsumedScheduleReservation(expected, EVIDENCE, str(uuid4()), "b" * 64, NOW,
                                              expected.operation_ceiling_bytes, "consumed")
        calls, children = [], []
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        marker = Path(directory.name) / "dial-marker"

        def consume(envelope, now):
            self.assertEqual((envelope, now), (expected, NOW))
            calls.append("consume")
            return receipt if admitted else None

        def load():
            self.assertEqual(calls, ["consume"])
            calls.append("load")
            return DSN

        def spawn():
            self.assertEqual(calls, ["consume", "load"])
            calls.append("spawn")
            child = subprocess.Popen([sys.executable, "-I", str(WORKER), mode, str(marker)],
                                     env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     close_fds=True, start_new_session=True)
            children.append(child)
            return child

        def invoke():
            return supervise_schedule(expected=expected, clock=lambda: NOW, consume_once=consume,
                                      load_private_database_url=load, spawn_fixed_worker=spawn)

        if admitted and mode == "success":
            decision = invoke()
            self.assertTrue(decision["should_run"])
            self.assertEqual(decision["recovery"]["reason"], "initialized")
        else:
            with self.assertRaisesRegex(ScheduleAdmissionHeld, "^schedule transfer admission held$|^supervised scheduler operation held$"):
                invoke()
        self.assertEqual(calls, ["consume", "load", "spawn"] if admitted else ["consume"])
        if admitted:
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].returncode)
            with self.assertRaises(ProcessLookupError):
                os.kill(children[0].pid, 0)
        else:
            self.assertEqual(children, [])
        if mode == "stuck":
            self.assertEqual(marker.read_text(), "admitted-dial-entered")
        else:
            self.assertFalse(marker.exists())
        return children

    def test_missing_receipt_does_not_load_or_spawn(self):
        self.run_case("success", admitted=False)

    def test_exact_receipt_private_pipe_success(self):
        self.run_case("success")

    def test_bad_binding_and_oversized_output_hold(self):
        for mode in ("wrong-binding", "overflow"):
            with self.subTest(mode=mode):
                self.run_case(mode)

    def test_cancellation_after_spawn_is_killed_and_reaped(self):
        with patch("job_scout.neon_schedule_supervisor._exchange", side_effect=KeyboardInterrupt):
            child, = self.run_case("cancel")
        self.assertEqual(child.returncode, -9)

    def test_actual_stuck_counted_worker_is_killed_and_reaped(self):
        start = time.monotonic()
        child, = self.run_case("stuck", seconds=4)
        self.assertEqual(child.returncode, -9)
        self.assertLess(time.monotonic() - start, 5.5)


if __name__ == "__main__":
    unittest.main()
