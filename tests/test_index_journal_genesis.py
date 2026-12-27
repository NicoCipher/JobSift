"""Disposable, no-network proof for the one-time protected GitHub initializer."""
import base64
import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from job_scout import index_journal_genesis as genesis
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from test_shared_index_slot_checkpoint import _seed

NOW = datetime(2027, 1, 1, 10, tzinfo=UTC)
HEAD = "a" * 40
CHILD = "b" * 40


class GenesisFixture:
    def __init__(self):
        self.head = genesis.INITIAL_README_HEAD
        self.calls = []
        self.rules = [(30622569, "deletion"), (30622569, "non_fast_forward"),
                      (30622569, "required_linear_history"), (30622677, "update")]
        self.unknown_ack = False
        self.accessible = 1
        self.ciphertext = b""

    def handler(self, request):
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        assert request.url.host == "api.github.com"
        body = json.loads(request.content) if request.content else {}
        journal = genesis._JOURNAL_PATH
        response = httpx.Response
        if path == f"/repos/{genesis._SOURCE_REPO}/actions/runs/123":
            return response(200, json={"id": 123, "run_attempt": 1, "event": "workflow_dispatch",
                "head_branch": "main", "head_sha": HEAD, "path": genesis._WORKFLOW,
                "repository": {"id": int(genesis._SOURCE_REPO_ID)}, "actor": {"id": genesis.OWNER_ID},
                "triggering_actor": {"id": genesis.OWNER_ID}})
        if path == f"/repos/{genesis._SOURCE_REPO}/git/ref/heads/main":
            return response(200, json={"ref": "refs/heads/main", "object": {"sha": HEAD}})
        if path == "/app":
            return response(200, json={"id": int(genesis.APP_ID), "slug": "nicocipher-jobsift-quota-writer",
                                        "owner": {"id": genesis.OWNER_ID}})
        if path == f"/app/installations/{genesis.INSTALLATION_ID}":
            return response(200, json={"id": int(genesis.INSTALLATION_ID), "app_id": int(genesis.APP_ID),
                "account": {"id": genesis.OWNER_ID}, "repository_selection": "selected",
                "permissions": genesis._PERMISSIONS, "suspended_at": None})
        if path == f"/app/installations/{genesis.INSTALLATION_ID}/access_tokens":
            assert body == {"repository_ids": [int(genesis.REPOSITORY_ID)], "permissions": genesis._PERMISSIONS}
            return response(201, json={"token": "ghs_synthetic", "permissions": genesis._PERMISSIONS,
                                        "expires_at": (NOW + timedelta(hours=1)).isoformat()})
        if path == "/installation/repositories":
            return response(200, json={"total_count": self.accessible, "repositories": [{"id": int(genesis.REPOSITORY_ID)}]})
        if path == "/installation/token":
            assert method == "DELETE"
            return response(204)
        if path == journal:
            return response(200, json={"id": int(genesis.REPOSITORY_ID), "full_name": genesis.REPOSITORY_NAME,
                                        "private": False, "owner": {"id": genesis.OWNER_ID}})
        if path.startswith(journal + "/rules/branches/"):
            return response(200, json=[{"ruleset_id": i, "type": kind, "ruleset_source_type": "Repository",
                                        "ruleset_source": genesis.REPOSITORY_NAME} for i, kind in self.rules])
        if path == journal + genesis._REF_PATH:
            return response(200, json={"ref": genesis.JOURNAL_REF, "object": {"type": "commit", "sha": self.head}})
        if path == journal + "/git/blobs" and method == "POST":
            self.ciphertext = base64.b64decode(body["content"])
            self.blob = genesis._git_sha("blob", self.ciphertext)
            return response(201, json={"sha": self.blob})
        if path == journal + "/git/trees" and method == "POST":
            assert body == {"tree": [{"path": genesis.STATE_PATH, "mode": "100644", "type": "blob", "sha": self.blob}]}
            self.tree = genesis._tree_sha(self.blob)
            self.tree_response = {"sha": self.tree, "truncated": False, "tree": [{"path": genesis.STATE_PATH,
                "mode": "100644", "type": "blob", "sha": self.blob, "size": len(self.ciphertext)}]}
            return response(201, json=self.tree_response)
        if path == journal + "/git/commits" and method == "POST":
            assert body["parents"] == [genesis.INITIAL_README_HEAD]
            self.commit_response = {"sha": CHILD, "parents": [{"sha": genesis.INITIAL_README_HEAD}], "tree": {"sha": self.tree}}
            return response(201, json=self.commit_response)
        if path == journal + "/git/refs/" + genesis.JOURNAL_REF.removeprefix("refs/"):
            assert method == "PATCH" and body == {"sha": CHILD, "force": False}
            self.head = CHILD
            if self.unknown_ack:
                raise httpx.ReadError("synthetic lost acknowledgement")
            return response(200, json={"ref": genesis.JOURNAL_REF, "object": {"sha": CHILD}})
        if path == journal + "/git/commits/" + CHILD:
            return response(200, json=self.commit_response)
        if path == journal + "/git/trees/" + self.tree:
            return response(200, json=self.tree_response)
        if path == journal + "/git/blobs/" + self.blob:
            return response(200, json={"encoding": "base64", "sha": self.blob, "size": len(self.ciphertext),
                                        "content": base64.b64encode(self.ciphertext).decode()})
        raise AssertionError("unexpected operation")

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler), trust_env=False)


class TestGenesis(unittest.TestCase):
    def setUp(self):
        self.fixture = GenesisFixture()
        self.raw = _seed()
        self.key = b"k" * 32
        self.rows = decode_counter_checkpoint(self.raw)
        self.env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": genesis._SOURCE_REPO,
            "GITHUB_REPOSITORY_ID": genesis._SOURCE_REPO_ID, "GITHUB_REPOSITORY_OWNER_ID": str(genesis.OWNER_ID),
            "GITHUB_ACTOR_ID": str(genesis.OWNER_ID), "GITHUB_ACTOR": "NicoCipher", "GITHUB_TRIGGERING_ACTOR": "NicoCipher",
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": HEAD, "GITHUB_WORKFLOW_SHA": HEAD,
            "GITHUB_WORKFLOW_REF": f"{genesis._SOURCE_REPO}/{genesis._WORKFLOW}@refs/heads/main", "GITHUB_RUN_ID": "123",
            "JOBSIFT_INDEX_GENESIS_RUN_ID": "123", "JOBSIFT_INDEX_GENESIS_HEAD": HEAD, "GITHUB_TOKEN": "synthetic",
            "JOBSIFT_INDEX_GENESIS_BASELINE": base64.b64encode(self.raw).decode(),
            "JOBSIFT_INDEX_GENESIS_DIGEST": hashlib.sha256(self.raw).hexdigest(),
            "JOBSIFT_INDEX_JOURNAL_AEAD_KEY": base64.b64encode(self.key).decode()}

    def test_exact_owner_pin_before_access(self):
        with self.fixture.client() as client:
            for bad in ({"GITHUB_RUN_ID": "124"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REF": "refs/heads/other"}):
                with self.assertRaises(genesis.GenesisHeld):
                    genesis._validate_run(client, self.env | bad)
            self.assertEqual(self.fixture.calls, [])
            genesis._validate_run(client, self.env)
            self.assertEqual(len(self.fixture.calls), 2)

    def test_baseline_requires_exact_digest_and_current_period(self):
        raw, rows, key, deadline = genesis._baseline(self.env, NOW)
        self.assertEqual(deadline, NOW + timedelta(hours=2))
        self.assertEqual((raw, rows, key), (self.raw, self.rows, self.key))
        with self.assertRaises(genesis.GenesisHeld):
            genesis._baseline(self.env | {"JOBSIFT_INDEX_GENESIS_DIGEST": "b" * 64}, NOW)
        with self.assertRaises(genesis.GenesisHeld):
            genesis._baseline(self.env, NOW + timedelta(days=1))
        with self.assertRaises(genesis.GenesisHeld):
            genesis._baseline(self.env | {"JOBSIFT_INDEX_GENESIS_BASELINE": ""}, NOW)

    def test_token_is_exact_repository_scope_and_revoked_on_mismatch(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        env = self.env | {"JOBSIFT_INDEX_WRITER_APP_PEM": pem}
        with self.fixture.client() as client:
            self.assertEqual(genesis._install_token(client, env, NOW), "ghs_synthetic")
            self.fixture.accessible = 2
            with self.assertRaises(genesis.GenesisHeld):
                genesis._install_token(client, env, NOW)
            self.assertEqual(self.fixture.calls[-1], ("DELETE", "/installation/token"))

    def test_exact_encrypted_genesis_and_repeat_rejected(self):
        with self.fixture.client() as client:
            genesis._write_genesis(client, "ghs_synthetic", self.raw, self.rows, self.key,
                                       deadline=NOW + timedelta(hours=2), clock=lambda: NOW)
            self.assertEqual(self.fixture.head, CHILD)
            self.assertNotIn(b"__state__", self.fixture.ciphertext)
            self.assertNotIn(self.raw, self.fixture.ciphertext)
            before = len([c for c in self.fixture.calls if c[0] == "PATCH"])
            with self.assertRaises(genesis.GenesisHeld):
                genesis._write_genesis(client, "ghs_synthetic", self.raw, self.rows, self.key,
                                       deadline=NOW + timedelta(hours=2), clock=lambda: NOW)
            self.assertEqual(len([c for c in self.fixture.calls if c[0] == "PATCH"]), before)

    def test_missing_protection_and_unknown_ref_ack_hold(self):
        with self.fixture.client() as client:
            self.fixture.rules.pop()
            with self.assertRaises(genesis.GenesisHeld):
                genesis._write_genesis(client, "ghs_synthetic", self.raw, self.rows, self.key,
                                       deadline=NOW + timedelta(hours=2), clock=lambda: NOW)
            self.assertFalse(any(c[0] == "POST" for c in self.fixture.calls))
            self.fixture.rules.append((30622677, "update"))
            self.fixture.unknown_ack = True
            with self.assertRaises(httpx.ReadError):
                genesis._write_genesis(client, "ghs_synthetic", self.raw, self.rows, self.key,
                                       deadline=NOW + timedelta(hours=2), clock=lambda: NOW)
            self.assertEqual(sum(method == "PATCH" for method, _ in self.fixture.calls), 1)

    def test_expiry_between_object_creation_and_ref_update_stops_write(self):
        ticks = iter((NOW, NOW + timedelta(hours=2)))
        with self.fixture.client() as client, self.assertRaises(genesis.GenesisHeld):
            genesis._write_genesis(client, "ghs_synthetic", self.raw, self.rows, self.key,
                                   deadline=NOW + timedelta(hours=2), clock=lambda: next(ticks))
        self.assertEqual(self.fixture.head, genesis.INITIAL_README_HEAD)
        self.assertFalse(any(method == "PATCH" for method, _ in self.fixture.calls))

    def test_initializer_workflow_is_manual_and_no_provider_credentials(self):
        text = Path(".github/workflows/index-journal-genesis.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("schedule:", text)
        self.assertIn("environment: jobsift-index-journal-genesis-dec27", text)
        for forbidden in ("NEON_DATABASE_URL", "HEADCOUNTLABS_API_KEY", "GOOGLE_SERVICE_ACCOUNT_JSON"):
            self.assertNotIn(forbidden, text)
