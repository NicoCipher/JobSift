import hashlib
import json
import os
import sys
import threading
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_canonical_profile_readonly import RAW, SCOPE, FakeConnection, Result

from job_scout.canonical_display_pin import PIN_MARKER, open_display_pin
from job_scout.canonical_profile_once import OWNER_ID, REF, REPO, REPO_ID, WORKFLOW, run_once
from job_scout.canonical_profile_readonly import CanonicalProfileHeld
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.private_link_report import recipient_public_key
from job_scout.storage import postgres_connect
from job_scout.storage.postgres import PostgresConnection
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres

NOW = datetime(2026, 12, 27, 1, tzinfo=UTC)
HOST = "synthetic.example.invalid"
POOLER = "synthetic-pooler.example.invalid"
RECIPIENT_PRIVATE = X25519PrivateKey.from_private_bytes(bytes(range(32)))
RECIPIENT = recipient_public_key(RECIPIENT_PRIVATE)
RECIPIENT_SHA256 = hashlib.sha256(RECIPIENT.encode("ascii")).hexdigest()


def environment(now=NOW):
    scope = {
        "client_id": SCOPE.client_id, "destination_id": SCOPE.destination_id,
        "spreadsheet_id": SCOPE.spreadsheet_id, "sheet_id": SCOPE.sheet_id,
        "client_name": SCOPE.client_name, "destination_name": SCOPE.destination_name,
    }
    raw = json.dumps(
        {"run_id": SCOPE.run_id, "head_sha": SCOPE.head_sha, "deadline": (now + timedelta(minutes=5)).isoformat(),
         "direct_host": HOST, "pooler_host": POOLER, "scope": scope, "recipient": RECIPIENT,
         "recipient_sha256": RECIPIENT_SHA256}, sort_keys=True, separators=(",", ":"),
    )
    return {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
        "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID, "GITHUB_ACTOR_ID": OWNER_ID,
        "GITHUB_REF": REF, "GITHUB_WORKFLOW_REF": f"{REPO}/{WORKFLOW}@{REF}",
        "GITHUB_SHA": SCOPE.head_sha, "GITHUB_WORKFLOW_SHA": SCOPE.head_sha,
        "GITHUB_RUN_ID": SCOPE.run_id, "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_ACTOR": "nicocipher", "GITHUB_TRIGGERING_ACTOR": "nicocipher",
        "JOBSIFT_CANONICAL_PIN": raw, "JOBSIFT_CANONICAL_PIN_SHA256": hashlib.sha256(raw.encode()).hexdigest(),
        "JOBSIFT_CANONICAL_MANUAL_APPROVAL": "one_read_only_profile",
        "JOBSIFT_CANONICAL_RECIPIENT_SHA256": RECIPIENT_SHA256,
        "JOBSIFT_CANONICAL_DATABASE_DSN": f"postgresql://neondb_owner:synthetic@{HOST}/jobsift?sslmode=require",
        "JOBSIFT_PROVISIONING_KEY": RAW,
    }


class NativeFixture(FakeConnection):
    def __init__(self, *, lost=False):
        super().__init__()
        self.closed = self.rolled_back = False
        self.lost = lost

    def execute(self, sql, params=None):
        if "jobsift_schema_metadata" in sql:
            self.calls.append((sql, params))
            return Result([{"schema_version": "postgres-v1"}])
        return super().execute(sql, params)

    def cursor(self):
        raw = self

        class Cursor:
            def execute(self, sql, params=None):
                # The real PostgresConnection translates qmarks before raw execute.
                self.result = raw.execute(sql, params)

            def fetchone(self):
                return self.result.fetchone()

            def fetchall(self):
                return self.result.fetchall()

        return Cursor()

    def rollback(self):
        self.rolled_back = True
        if self.lost:
            raise RuntimeError("private-canary")

    def close(self):
        self.closed = True


class ManualTests(unittest.TestCase):
    def test_exact_run_one_read_only_connect_and_close(self):
        fixture = NativeFixture()
        calls = []

        def connect(conninfo, **kwargs):
            self.assertEqual(conninfo, "")
            calls.append(kwargs)
            return fixture

        markers = run_once(environment(), clock=lambda: NOW, connect=connect, wrap=PostgresConnection)
        self.assertTrue(markers[0].startswith("JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT="))
        self.assertTrue(markers[1].startswith(PIN_MARKER))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["dbname"], "jobsift")
        self.assertEqual(calls[0]["host"], HOST)
        self.assertEqual(calls[0]["sslmode"], "verify-full")
        self.assertIsNone(calls[0]["prepare_threshold"])
        self.assertTrue(fixture.closed and fixture.rolled_back)
        self.assertEqual(sum("current_database()" in q for q, _ in fixture.calls), 1)
        self.assertEqual(sum("public.client_delivery_profiles" in q for q, _ in fixture.calls), 1)
        self.assertTrue(all(q.startswith("SET ") or q.lstrip().startswith("SELECT ") for q, _ in fixture.calls))

    def test_exact_pooler_pin_preserves_host_and_disable_prepared_statements(self):
        fixture = NativeFixture()
        calls = []
        env = environment()
        env["JOBSIFT_CANONICAL_DATABASE_DSN"] = f"postgresql://neondb_owner:synthetic@{POOLER}/jobsift?sslmode=require"
        markers = run_once(env, clock=lambda: NOW, connect=lambda conninfo, **kw: calls.append(kw) or fixture,
                          wrap=PostgresConnection)
        self.assertTrue(markers[0].startswith("JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT="))
        self.assertTrue(markers[1].startswith(PIN_MARKER))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["host"], POOLER)
        self.assertEqual(calls[0]["sslmode"], "verify-full")
        self.assertIsNone(calls[0]["prepare_threshold"])
        self.assertTrue(fixture.closed and fixture.rolled_back)

    def test_pin_recipient_in_same_read_and_no_extra_query(self):
        env = environment()
        fixture = NativeFixture()
        fixture.managed = True
        fixture.managed_labels = ("Actual synthetic managed", "Actual synthetic destination")
        markers = run_once(env, clock=lambda: NOW, connect=lambda conninfo, **kw: fixture,
                           wrap=PostgresConnection)
        self.assertEqual(len(markers), 2)
        self.assertTrue(fixture.closed and fixture.rolled_back)
        self.assertEqual(sum("public.client_delivery_profiles" in q for q, _ in fixture.calls), 1)
        profile_id = delivery_profile_control_id(SCOPE.client_id, SCOPE.destination_id)
        value = open_display_pin(RECIPIENT_PRIVATE, markers[1], run_id=SCOPE.run_id,
                                 head_sha=SCOPE.head_sha, attempt=1, profile_id=profile_id,
                                 pin_sha256=env["JOBSIFT_CANONICAL_PIN_SHA256"])
        self.assertEqual(value["clientName"], fixture.managed_labels[0])
        self.assertEqual(value["destinationName"], fixture.managed_labels[1])
        self.assertNotIn(fixture.managed_labels[0], "".join(markers))
        self.assertNotIn(RAW, "".join(markers))
        self.assertNotIn(SCOPE.spreadsheet_id, "".join(markers))

    def test_wrong_recipient_digest_holds_before_connect(self):
        env = environment()
        env["JOBSIFT_CANONICAL_RECIPIENT_SHA256"] = "0" * 64
        calls = []
        with self.assertRaises(ValueError):
            run_once(env, clock=lambda: NOW, connect=lambda conninfo, **kw: calls.append(kw),
                     wrap=PostgresConnection)
        self.assertEqual(calls, [])

    def test_additional_recipient_sealing_failure_holds_whole_result(self):
        fixture = NativeFixture()
        with (
            patch("job_scout.canonical_display_pin.seal_display_pin", side_effect=ValueError("private")),
            self.assertRaisesRegex(CanonicalProfileHeld, "canonical profile display held"),
        ):
            run_once(environment(), clock=lambda: NOW, connect=lambda conninfo, **kw: fixture,
                     wrap=PostgresConnection)
        self.assertTrue(fixture.closed)
        self.assertEqual(sum("public.client_delivery_profiles" in q for q, _ in fixture.calls), 1)

    def test_distinct_exact_host_pins_required(self):
        for pooler in (HOST, "", "synthetic*.example.invalid"):
            env = environment()
            pin = json.loads(env["JOBSIFT_CANONICAL_PIN"])
            pin["pooler_host"] = pooler
            env["JOBSIFT_CANONICAL_PIN"] = json.dumps(pin, sort_keys=True, separators=(",", ":"))
            env["JOBSIFT_CANONICAL_PIN_SHA256"] = hashlib.sha256(env["JOBSIFT_CANONICAL_PIN"].encode()).hexdigest()
            calls = []
            with self.assertRaises(ValueError):
                run_once(env, clock=lambda: NOW, connect=lambda conninfo, _calls=calls, **kw: _calls.append(kw), wrap=PostgresConnection)
            self.assertEqual(calls, [])

    def test_wrong_run_scope_target_and_ambient_hold_before_connect(self):
        for env_patch in (
            {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REF": "refs/heads/main"},
            {"JOBSIFT_CANONICAL_MANUAL_APPROVAL": ""},
            {"JOBSIFT_CANONICAL_PIN_SHA256": "0" * 64},
            {"JOBSIFT_PROVISIONING_KEY": ""}, {"PGHOST": "other"},
            {"GOOGLE_SERVICE_ACCOUNT_JSON": "{}"},
            {"NEON_DATABASE_URL": "synthetic"},
            {"JOBSIFT_CANONICAL_DATABASE_DSN": f"postgresql://neondb_owner:synthetic@{HOST}/neondb"},
            {"JOBSIFT_CANONICAL_DATABASE_DSN": f"postgresql://other:synthetic@{HOST}/jobsift"},
            {"JOBSIFT_CANONICAL_DATABASE_DSN": "postgresql://neondb_owner:synthetic@other.invalid/jobsift"},
        ):
            env = environment() | env_patch
            calls = []
            with self.assertRaises(ValueError):
                run_once(env, clock=lambda: NOW, connect=lambda conninfo, _calls=calls, **kw: _calls.append(kw), wrap=lambda raw: raw)
            self.assertEqual(calls, [])

    def test_actual_driver_boundary_consumes_before_connect_and_never_retries(self):
        now = datetime.now(UTC)
        env = environment(now)
        fixture = NativeFixture()
        calls = []
        row_factory = object()

        def driver(conninfo, **kwargs):
            calls.append((conninfo, kwargs))
            return fixture

        modules = {"psycopg": SimpleNamespace(connect=driver),
                   "psycopg.rows": SimpleNamespace(dict_row=row_factory)}
        with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, modules), patch.object(
            postgres_connect, "_manual_display_consumed", threading.Event(),
        ):
            markers = run_once(os.environ)
            self.assertTrue(markers[0].startswith("JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT="))
            self.assertTrue(markers[1].startswith(PIN_MARKER))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "")
            self.assertIs(calls[0][1]["row_factory"], row_factory)
            with self.assertRaises(NeonTransferAdmissionHeld):
                run_once(os.environ)
            self.assertEqual(len(calls), 1)

    def test_actual_driver_failure_is_consumed_before_retry(self):
        env = environment(datetime.now(UTC))
        calls = []

        def driver(*args, **kwargs):
            calls.append((args, kwargs))
            raise OSError("synthetic driver failure")

        modules = {"psycopg": SimpleNamespace(connect=driver),
                   "psycopg.rows": SimpleNamespace(dict_row=object())}
        with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, modules), patch.object(
            postgres_connect, "_manual_display_consumed", threading.Event(),
        ):
            with self.assertRaises(OSError):
                run_once(os.environ)
            with self.assertRaises(NeonTransferAdmissionHeld):
                run_once(os.environ)
            self.assertEqual(len(calls), 1)

    def test_seam_rejects_kwargs_mismatch_forged_context_and_guard(self):
        env = environment()
        calls = []

        def driver(*args, **kwargs):
            calls.append((args, kwargs))
            return NativeFixture()

        with self.assertRaises(NeonTransferAdmissionHeld):
            connect_postgres("canonical_profile_display", "", manual_env=env, manual_clock=lambda: NOW,
                             legacy_connect=driver, sslmode="disable")
        with self.assertRaises(NeonTransferAdmissionHeld):
            connect_postgres("canonical_profile_display", "", manual_env=env, manual_clock=lambda: NOW)
        with patch.dict(os.environ, {"JOBSIFT_NEON_TRANSFER_GUARD": "true"}), self.assertRaises(NeonTransferAdmissionHeld):
            run_once(env, clock=lambda: NOW, connect=driver, wrap=PostgresConnection)
        with self.assertRaises(NeonTransferAdmissionHeld):
            connect_postgres("repository", "", manual_env=env, manual_clock=lambda: NOW, legacy_connect=driver)
        self.assertEqual(calls, [])

    def test_unknown_close_or_rollback_never_returns_receipt(self):
        fixture = NativeFixture(lost=True)
        with self.assertRaises(RuntimeError):
            run_once(environment(), clock=lambda: NOW, connect=lambda conninfo, **kw: fixture, wrap=lambda raw: raw)
        self.assertTrue(fixture.closed)


if __name__ == "__main__":
    unittest.main()
