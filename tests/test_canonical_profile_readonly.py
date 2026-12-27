import base64
import json
import unittest
from dataclasses import replace

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.canonical_profile_readonly import (
    CONTEXT,
    MARKER,
    CanonicalProfileHeld,
    CanonicalProfileScope,
    read_profile_display,
)
from job_scout.delivery_profiles import delivery_profile_control_id

KEY = bytes(range(32))
RAW = base64.urlsafe_b64encode(KEY).decode().rstrip("=")
SCOPE = CanonicalProfileScope(
    "123", "a" * 40, 1, "synthetic-client", "synthetic-dest", "synthetic_sheet",
    12, "Synthetic owner client", "Synthetic destination",
)


class Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class FakeConnection:
    is_postgres = True

    def __init__(self, *, database="jobsift", rows=1, invalid=False, managed=False,
                 shadow=False, preview=False, managed_labels=None):
        self.calls = []
        self.database = database
        self.rows = rows
        self.invalid = invalid
        self.managed = managed
        self.shadow = shadow
        self.preview = preview
        self.managed_labels = managed_labels

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if sql.startswith("SET "):
            return Result([])
        if "current_database()" in sql:
            return Result([{
                "observed_at": "2026-12-27T00:00:00+00:00", "database_name": self.database,
                "user_name": "neondb_owner", "session_name": "neondb_owner", "read_only": "on",
            }])
        if self.invalid:
            raise RuntimeError("private-canary")
        assert "LIMIT 2" in sql and params == (
            SCOPE.client_id, SCOPE.destination_id, SCOPE.spreadsheet_id, SCOPE.sheet_id,
        )
        # Model shadowing and a review destination that otherwise shares scope.
        # The canonical qualification/purpose predicate must prevent them.
        if self.shadow and "FROM public.client_delivery_profiles" not in sql:
            raise AssertionError("noncanonical table resolved")
        if self.preview and ("->>'purpose'='verified'" in sql and
                             "->'preview_of_destination_id'='null'::jsonb" in sql):
            return Result([])
        return Result([{
            "profile_status": "active", "delivery_mode": "review", "daily_quota": 1,
            "sheet_status": "ready", "operator_managed": self.managed,
            "client_name": (self.managed_labels[0] if self.managed_labels is not None else SCOPE.client_name) if self.managed else None,
            "destination_name": (self.managed_labels[1] if self.managed_labels is not None else SCOPE.destination_name) if self.managed else None,
        }] * self.rows)


class CanonicalReadTests(unittest.TestCase):
    def test_exact_original_and_private_projection(self):
        for managed in (True, False):
            connection = FakeConnection(managed=managed)
            marker = read_profile_display(connection, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)
            self.assertTrue(marker.startswith(MARKER))
            self.assertNotIn("JOBSIFT_OPERATOR_STATE=", marker)
            self.assertNotIn(SCOPE.client_name, marker)
            self.assertNotIn(SCOPE.spreadsheet_id, marker)
            profile_id = delivery_profile_control_id(SCOPE.client_id, SCOPE.destination_id)
            version, iv, ciphertext, tag = marker.removeprefix(MARKER).split(".")
            self.assertEqual(version, "v1")

            def decode(value):
                return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

            context = f"{CONTEXT}:{SCOPE.run_id}:1:{SCOPE.head_sha}:{profile_id}"
            data = json.loads(AESGCM(KEY).decrypt(decode(iv), decode(ciphertext) + decode(tag), context.encode()))
            self.assertTrue(data["display_only"])
            self.assertFalse(data["controls_available"])
            self.assertFalse(data["catalogue_complete"])
            self.assertTrue(data["truncated"])
            self.assertEqual(data["profiles"][0]["profile_id"], profile_id)
            self.assertEqual(data["profiles"][0]["profile_status"], "active")
            self.assertIsNone(data["profiles"][0]["delivered_today"])
            self.assertEqual(len(connection.calls), 5)

    def test_managed_exact_join_labels_not_owner_fallback(self):
        labels = ("Actual synthetic managed", "Actual synthetic destination")
        connection = FakeConnection(managed=True, managed_labels=labels)
        marker = read_profile_display(connection, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)
        profile_id = delivery_profile_control_id(SCOPE.client_id, SCOPE.destination_id)
        _, iv, ciphertext, tag = marker.removeprefix(MARKER).split(".")

        def decode(value):
            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

        context = f"{CONTEXT}:{SCOPE.run_id}:1:{SCOPE.head_sha}:{profile_id}"
        data = json.loads(AESGCM(KEY).decrypt(decode(iv), decode(ciphertext) + decode(tag), context.encode()))
        self.assertEqual((data["profiles"][0]["client_name"], data["profiles"][0]["destination_name"]), labels)
        self.assertNotIn(labels[0], marker)
        self.assertEqual(len(connection.calls), 5)
        for bad in ((None, labels[1]), (labels[0], ""), (" " + labels[0], labels[1])):
            invalid = FakeConnection(managed=True, managed_labels=bad)
            with self.assertRaises(CanonicalProfileHeld):
                read_profile_display(invalid, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)

    def test_wrong_database_does_not_read_profile(self):
        connection = FakeConnection(database="neondb")
        with self.assertRaisesRegex(CanonicalProfileHeld, "^canonical profile display held$"):
            read_profile_display(connection, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)
        self.assertEqual(len(connection.calls), 4)

    def test_unknown_duplicate_and_failed_read_hold(self):
        for connection in (FakeConnection(rows=0), FakeConnection(rows=2), FakeConnection(invalid=True)):
            with self.assertRaisesRegex(CanonicalProfileHeld, "^canonical profile display held$"):
                read_profile_display(connection, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)
            self.assertEqual(len(connection.calls), 5)

    def test_public_schema_and_verified_destination_only(self):
        connection = FakeConnection(shadow=True)
        self.assertTrue(read_profile_display(connection, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64).startswith(MARKER))
        sql = connection.calls[-1][0]
        for relation in ("client_delivery_profiles", "client_sheet_destinations", "operator_clients"):
            self.assertIn("public." + relation, sql)
        self.assertEqual(len(connection.calls), 5)
        preview = FakeConnection(preview=True)
        with self.assertRaises(CanonicalProfileHeld):
            read_profile_display(preview, scope=SCOPE, raw_key=RAW, pin_sha256="c" * 64)
        self.assertIn("->>'purpose'='verified'", preview.calls[-1][0])
        self.assertIn("->'preview_of_destination_id'='null'::jsonb", preview.calls[-1][0])
        self.assertEqual(len(preview.calls), 5)

    def test_invalid_scope_or_key_no_query(self):
        for scope, key in ((replace(SCOPE, attempt=2), RAW), (SCOPE, "")):
            connection = FakeConnection()
            with self.assertRaises(CanonicalProfileHeld):
                read_profile_display(connection, scope=scope, raw_key=key, pin_sha256="c" * 64)
            self.assertEqual(connection.calls, [])
