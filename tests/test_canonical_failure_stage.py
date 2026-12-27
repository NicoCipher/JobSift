"""All public diagnostics are fixed phase labels, with fake native I/O only."""
import contextlib
import hashlib
import io
import json
import os
import socket
import unittest
from unittest.mock import patch

from test_canonical_profile_once import NOW, NativeFixture, environment
from test_canonical_profile_readonly import Result

from job_scout import canonical_profile_once as runner
from job_scout.canonical_profile_readonly import DisplayStage
from job_scout.storage.postgres import PostgresConnection
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld

CANARY = "PRIVATE-CANARY"


class FailureFixture(NativeFixture):
    def __init__(self, phase):
        super().__init__()
        self.phase = phase

    def execute(self, sql, params=None):
        if self.phase == "transaction" and sql.startswith("SET TRANSACTION"):
            raise RuntimeError(CANARY)
        if self.phase == "identity" and "current_database()" in sql:
            raise RuntimeError(CANARY)
        if self.phase == "schema" and "jobsift_schema_metadata" in sql:
            return Result([{"schema_version": CANARY}])
        if self.phase in {"profile", "profile_close"} and "public.client_delivery_profiles" in sql:
            raise RuntimeError(CANARY)
        if self.phase == "labels" and "public.client_delivery_profiles" in sql:
            return Result([{"operator_managed": True,"client_name": None}])
        return super().execute(sql, params)

    def rollback(self):
        if self.phase == "rollback":
            raise RuntimeError(CANARY)
        super().rollback()

    def close(self):
        super().close()
        if self.phase in {"close", "profile_close"}:
            raise RuntimeError(CANARY)


class FailureStageTests(unittest.TestCase):
    def test_native_failure_phases_preserve_guard_and_never_print_canary(self):
        actual = runner.run_once
        for phase in ("pin", "context", "expiry", "recipient", "scope", "target", "authority", "preconnect",
                      "driver", "transaction", "identity", "schema", "profile", "labels", "receipt",
                      "recipient_receipt", "rollback", "close", "profile_close"):
            with self.subTest(phase=phase):
                env = environment()
                if phase == "pin": env["JOBSIFT_CANONICAL_PIN_SHA256"] = CANARY
                if phase == "context": env["GITHUB_REF"] = CANARY
                if phase in {"expiry", "scope"}:
                    pin = json.loads(env["JOBSIFT_CANONICAL_PIN"])
                    if phase == "expiry": pin["deadline"] = CANARY
                    else: pin["scope"]["sheet_id"] = -1
                    encoded = json.dumps(pin, sort_keys=True, separators=(",", ":"))
                    env["JOBSIFT_CANONICAL_PIN"] = encoded
                    env["JOBSIFT_CANONICAL_PIN_SHA256"] = hashlib.sha256(encoded.encode()).hexdigest()
                if phase == "recipient": env["JOBSIFT_CANONICAL_RECIPIENT_SHA256"] = CANARY
                if phase == "target": env["JOBSIFT_CANONICAL_DATABASE_DSN"] = CANARY
                if phase == "authority": env["JOBSIFT_PROVISIONING_KEY"] = CANARY
                raw = FailureFixture(phase)
                calls = []
                def connect(*_args, **_kwargs):
                    calls.append(True)
                    if phase == "driver": raise RuntimeError(CANARY)
                    return raw
                def invoke(_env, *, _stage):
                    return actual(env, clock=lambda: NOW, connect=connect, wrap=PostgresConnection, _stage=_stage)
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, {}, clear=True))
                    stack.enter_context(patch.object(socket.socket,"connect",side_effect=AssertionError("network denied")))
                    stack.enter_context(patch("socket.getaddrinfo",side_effect=AssertionError("DNS denied")))
                    stack.enter_context(patch.object(runner,"run_once",side_effect=invoke))
                    if phase == "preconnect": stack.enter_context(patch.object(runner,"connect_postgres",side_effect=NeonTransferAdmissionHeld(CANARY)))
                    if phase == "receipt": stack.enter_context(patch("job_scout.canonical_profile_readonly.seal_evidence",side_effect=RuntimeError(CANARY)))
                    if phase == "recipient_receipt": stack.enter_context(patch("job_scout.canonical_display_pin.seal_display_pin",side_effect=RuntimeError(CANARY)))
                    out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    with self.assertRaises(SystemExit) as held: runner.main()
                expected = "profile" if phase == "profile_close" else phase
                self.assertEqual(str(held.exception),"CANONICAL_DISPLAY_HELD_NO_RETRY:"+expected)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn(CANARY,str(held.exception))
                self.assertLessEqual(len(calls),1)
                if phase in {"pin","context","expiry","recipient","scope","target","authority","preconnect"}:
                    self.assertEqual(calls,[])
                elif phase != "driver":
                    self.assertTrue(raw.closed)

    def test_untrusted_stage_is_not_rendered(self):
        def fail(_env, *, _stage):
            _stage(CANARY)
            raise RuntimeError(CANARY)
        with patch.object(runner,"run_once",side_effect=fail), self.assertRaises(SystemExit) as held:
            runner.main()
        self.assertEqual(str(held.exception),"CANONICAL_DISPLAY_HELD_NO_RETRY:"+DisplayStage.PIN.value)
