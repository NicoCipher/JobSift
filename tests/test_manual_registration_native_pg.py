"""Opt-in native PG18 runner proof; only an explicit disposable loopback CI DB.

No production credential, source or Google access. The runner-facing pinned
synthetic DSN is intercepted before libpq; the real SQL transaction executes
on a newly created isolated loopback database. TLS kwargs are verified, but
network TLS to a real hosted endpoint is deliberately not exercised.
"""
from __future__ import annotations

import json
import base64
from hashlib import sha256
import os
import socket
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from test_manual_test_registration_once import Response, Session, scope

from job_scout.delivery_destinations import DELIVERY_FIELDS
from job_scout.domain.daily_batch import BatchConflict
from job_scout.manual_test_registration_once import (
    TOKEN_URI,
    RegistrationTrace,
    run_once,
)
from job_scout.operator_clients import provisioning_payload_sha256

LOCAL_CI = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
SYNTHETIC_DSN = "postgresql://neondb_owner:fixture-pass@fixture.invalid/jobsift?sslmode=require&channel_binding=require"
TABLES = (
    "operator_clients",
    "client_sheet_destinations",
    "client_delivery_profiles",
    "operator_provisioning_requests",
    "exports",
    "group_deliveries",
    "daily_batches",
)


class ManualRegistrationNativeTests(unittest.TestCase):
    def setUp(self):
        if (
            os.getenv("JOBSIFT_NATIVE_MANUAL_REGISTRATION_TEST") != "synthetic-local-pg"
            or os.getenv("JOBSIFT_TEST_POSTGRES_URL") != LOCAL_CI
            or any(name.startswith("PG") for name in os.environ)
        ):
            self.skipTest("requires explicitly disposable loopback PostgreSQL service")
        try:
            import psycopg
            from psycopg import sql
            from psycopg.rows import dict_row
        except ImportError:
            self.skipTest("requires native psycopg in disposable CI")
        self.real_connect = psycopg.connect
        self.dict_row = dict_row
        self.name = "jobsift_manual_native_" + uuid4().hex
        self.local_url = f"postgresql://postgres:postgres@127.0.0.1:5432/{self.name}"
        with self.real_connect(LOCAL_CI, autocommit=True, connect_timeout=5) as conn:
            self.version = conn.info.server_version
            if self.version < 160000:
                self.skipTest("requires PostgreSQL 16 or newer")
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.name)))

        def cleanup():
            with self.real_connect(LOCAL_CI, autocommit=True, connect_timeout=5) as conn:
                conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(self.name)))

        self.addCleanup(cleanup)
        schema = Path(__file__).resolve().parents[1] / "job_scout/storage"
        with self.real_connect(self.local_url, autocommit=True, connect_timeout=5) as conn:
            for statement in (schema / "postgres_schema.sql").read_text().split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute((schema / "postgres_operator_immutability.sql").read_text())
        request = {
            "request_id": str(uuid4()), "operation": "create_client", "profile_status": "paused",
            "sheet_id": 0, "header_sha256": sha256(json.dumps(list(DELIVERY_FIELDS), ensure_ascii=False,
                                                                  separators=(",", ":")).encode()).hexdigest(),
            "payload": {
                "client_name": "Synthetic Native Fixture",
                "criteria": {"role_titles": ["Software Engineer"], "country": "US",
                             "work_modes": ["remote"], "freshness_hours": 72},
                "daily_limit": 1, "delivery_mode": "review", "timezone": "Africa/Lagos",
                "sheet": {"url": "new-test", "tab": "Sheet1",
                          "column_mapping": {name: name for name in DELIVERY_FIELDS}},
            },
        }
        self.request = request
        value = {"request": request, "service_account_email": "fixture@example.invalid",
                 "database_host": "fixture.invalid", "database_name": "neondb",
                 "database_role": "neondb_owner", "excluded_workbook": "synthetic-other"}
        self.env = scope()
        self.env.update(
            JOBSIFT_MANUAL_REGISTER_ENVELOPE=json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ),
            JOBSIFT_MANUAL_REGISTER_PIN_DIGEST=provisioning_payload_sha256(value),
            JOBSIFT_MANUAL_REGISTER_DIRECT_DSN=SYNTHETIC_DSN,
            GOOGLE_SERVICE_ACCOUNT_JSON=json.dumps({
                "type": "service_account", "client_email": "fixture@example.invalid",
                "token_uri": TOKEN_URI,
            }),
        )

    def counts(self):
        with self.real_connect(self.local_url, connect_timeout=5) as conn:
            return [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES]

    def assert_registered(self):
        self.assertEqual(self.counts(), [1, 1, 1, 1, 0, 0, 0])
        with self.real_connect(self.local_url, connect_timeout=5) as conn:
            self.assertEqual(conn.execute(
                "SELECT status,delivery_mode,daily_quota FROM client_delivery_profiles"
            ).fetchone(), ("paused", "review", 1))
            self.assertEqual(conn.execute(
                "SELECT operation,state,request_sha256,payload_json FROM operator_provisioning_requests"
            ).fetchone(), ("create_client", "completed", provisioning_payload_sha256(self.request), "{}"))

    def invoke(self, mode):
        from job_scout import manual_test_registration_once as runner

        calls = []
        fake_sheet = Session()
        trace = RegistrationTrace()
        real_register = runner.register_prepared_paused_client

        class TokenSession:
            def request(_, method, url, **kwargs):
                calls.append("token")
                self.assertEqual((method, url), ("POST", TOKEN_URI))
                self.assertFalse(kwargs["allow_redirects"])
                return Response({"access_token": "synthetic-token"})

        @contextmanager
        def fake_session():
            yield TokenSession() if not calls else fake_sheet

        def credentials(config, scopes):
            self.assertEqual(config["client_email"], "fixture@example.invalid")
            self.assertEqual(scopes, ["https://www.googleapis.com/auth/spreadsheets.readonly"])

            def refresh(transport):
                self.assertEqual(transport(TOKEN_URI, method="POST", body=b"synthetic").status, 200)

            return SimpleNamespace(refresh=refresh, token="synthetic-token")

        @contextmanager
        def loopback_only(*args, **kwargs):
            self.assertEqual(args, ())
            self.assertEqual(kwargs, {
                "row_factory": self.dict_row, "autocommit": False, "connect_timeout": 5,
                "sslmode": "verify-full", "sslrootcert": "/etc/ssl/certs/ca-certificates.crt",
                "host": "fixture.invalid", "port": 5432, "dbname": "neondb",
                "user": "neondb_owner", "password": "fixture-pass", "channel_binding": "require",
            })
            calls.append("connection")
            # Only these literal locally generated fixture credentials ever
            # reach libpq; runner-supplied DSN/host/TLS options are never reused.
            with self.real_connect(
                self.local_url, row_factory=self.dict_row, autocommit=False, connect_timeout=5
            ) as raw:
                yield raw
            if mode == "commit_unconfirmed":
                raise RuntimeError("synthetic lost commit acknowledgement")

        def register(repository, **kwargs):
            result = real_register(repository, **kwargs)
            calls.append("registered")
            raw = repository.connection._connection
            settings = raw.execute(
                "SELECT current_setting('transaction_timeout') AS timeout, "
                "current_setting('statement_timeout') AS statement, "
                "current_setting('lock_timeout') AS lock_timeout, "
                "EXISTS (SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() "
                "AND locktype='advisory' AND granted) AS writer_lock"
            ).fetchone()
            self.assertEqual(settings, {
                "timeout": "10s", "statement": "2s", "lock_timeout": "1s", "writer_lock": True,
            })
            if mode == "rollback":
                raise BatchConflict("synthetic failure before commit")
            return result

        # No actual HTTP/socket provider; real psycopg C client can only reach
        # the exact loopback database through the intercepted connector above.
        with (
            patch.dict(os.environ, {"JOBSIFT_PROVISIONING_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}, clear=True),
            patch.object(socket.socket, "connect", side_effect=AssertionError("no Python network")),
            patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")),
            patch("psycopg.connect", side_effect=loopback_only),
            patch("google.oauth2.service_account.Credentials.from_service_account_info", side_effect=credentials),
            patch.object(runner, "_isolated_http_session", side_effect=fake_session),
            patch.object(runner, "register_prepared_paused_client", side_effect=register),
        ):
            if self.version < 170000:
                from psycopg.errors import UndefinedObject
                with self.assertRaises(UndefinedObject):
                    run_once(self.env, trace=trace)
            elif mode == "rollback":
                with self.assertRaises(BatchConflict):
                    run_once(self.env, trace=trace)
            elif mode == "commit_unconfirmed":
                with self.assertRaisesRegex(RuntimeError, "^synthetic lost commit acknowledgement$"):
                    run_once(self.env, trace=trace)
            else:
                encrypted = run_once(self.env, trace=trace)
                version, iv, ciphertext, tag = encrypted.split(".")
                self.assertEqual(version, "v1")
                def decode(value):
                    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                receipt = json.loads(AESGCM(bytes(32)).decrypt(decode(iv), decode(ciphertext) + decode(tag), None))
                self.assertEqual(receipt["request_id"], self.request["request_id"])
                self.assertEqual(receipt["request_sha256"], provisioning_payload_sha256(self.request))
                self.assertEqual(receipt["run_id"], self.env["GITHUB_RUN_ID"])
                self.assertEqual(receipt["head_sha"], self.env["GITHUB_SHA"])
                self.assertEqual(receipt["result"]["profile_status"], "paused")
                self.assertFalse(receipt["catalogue_complete"])
                self.assertFalse(receipt["controls_available"])
        self.assertEqual(calls, ["token", "connection"] + (["registered"] if self.version >= 170000 else []))
        self.assertEqual(len(fake_sheet.calls), 3)
        return trace.stage

    def test_native_pg18_success_or_pg16_preflight_hold(self):
        stage = self.invoke("success")
        if self.version < 170000:
            self.assertEqual(stage, "DATABASE_PREFLIGHT")
            self.assertEqual(self.counts(), [0] * 7)
        else:
            self.assertEqual(stage, "COMMIT_UNCONFIRMED")
            self.assert_registered()

    def test_native_rollback_no_receipt_or_delivery(self):
        if self.version < 170000:
            self.skipTest("transaction_timeout requires PostgreSQL 17+")
        self.assertEqual(self.invoke("rollback"), "REGISTRATION_TRANSACTION")
        self.assertEqual(self.counts(), [0] * 7)

    def test_native_lost_commit_ack_no_automatic_replay(self):
        if self.version < 170000:
            self.skipTest("transaction_timeout requires PostgreSQL 17+")
        self.assertEqual(self.invoke("commit_unconfirmed"), "COMMIT_UNCONFIRMED")
        # Exact receipt shows the commit actually happened despite failure.
        # Never replay the source/Google/registration in this test.
        self.assert_registered()
