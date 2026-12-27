"""No actual GitHub requests: exact Git-object wire contract with fake HTTP."""
import base64
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Lock

import httpx
from test_neon_shared_transfer_journal import EVIDENCE, KEY, NOW, STATE, claim
from test_neon_shared_transfer_journal import SCOPE as ORIGINAL_SCOPE

from job_scout.neon_github_journal_transport import (
    COMMIT_MESSAGE,
    JOURNAL_REF,
    OWNER_ID,
    REF_SUFFIX,
    REPOSITORY,
    REPOSITORY_ID,
    ROOT,
    STATE_PATH,
    GitHubJournalHeld,
    GitHubJournalTransport,
    VerifiedGitHubJournalWriter,
    _git_sha,
    _tree_sha,
)
from job_scout.neon_transfer_journal import (
    JournalRecord,
    PinnedJournalPredecessor,
    SharedTransferJournal,
    _decode_state,
    _encode_state,
)

SCOPE = replace(ORIGINAL_SCOPE, ref=JOURNAL_REF)
TOKEN = "fixture-not-a-real-github-token"


def pin(record):
    return PinnedJournalPredecessor(record.head_sha, record.parent_sha, hashlib.sha256(record.ciphertext).hexdigest())


class GitFixture:
    """Atomic fake nonforce ref update, content addressed tree/blob, no network."""

    def __init__(self, mode=None, barrier=None):
        self.mode, self.barrier = mode, barrier
        self.lock = Lock()
        self.head = "c" * 40
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.calls = []
        self.patches = 0
        self.parent = "d" * 40
        ciphertext = _encode_state(STATE, SCOPE, self.parent, KEY, NOW)
        blob = _git_sha("blob", ciphertext)
        tree = _tree_sha(blob)
        self.blobs[blob] = ciphertext
        self.trees[tree] = blob
        self.commits[self.head] = (self.parent, tree)

    def record(self):
        previous, tree = self.commits[self.head]
        return JournalRecord(self.head, previous, self.blobs[self.trees[tree]])

    def ref(self):
        return {"ref": JOURNAL_REF, "object": {"type": "commit", "sha": self.head}}

    def tree(self, sha):
        blob = self.trees[sha]
        return {"sha": sha, "truncated": False, "tree": [
            {"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": blob, "size": len(self.blobs[blob])}
        ]}

    def __call__(self, request):
        assert request.url.scheme == "https" and request.url.host == "api.github.com"
        assert str(request.url).startswith(ROOT) and not request.url.query
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert request.headers["Accept-Encoding"] == "identity"
        assert "cookie" not in request.headers
        path = str(request.url).removeprefix(ROOT)
        method = request.method
        body = json.loads(request.content) if request.content else None
        with self.lock:
            self.calls.append((method, path, body))
        if method == "PATCH" and self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            return self._respond(method, path, body)

    def _respond(self, method, path, body):
        if method == "GET" and path == "":
            return httpx.Response(200, json={"id": int(REPOSITORY_ID), "full_name": REPOSITORY, "private": False,
                                             "owner": {"id": OWNER_ID, "login": "NicoCipher"}})
        if method == "GET" and path == "/git/ref/" + REF_SUFFIX:
            if self.mode == "redirect":
                return httpx.Response(302, headers={"location": "https://foreign.invalid/token"})
            if self.mode == "readback-denied" and self.patches:
                return httpx.Response(503, json={})
            return httpx.Response(200, json=self.ref())
        if method == "GET" and path.startswith("/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            parent, tree = self.commits[sha]
            return httpx.Response(200, json={"sha": sha, "tree": {"sha": tree},
                "parents": [{"sha": "e" * 40 if self.mode == "wrong-parent" else parent}]})
        if method == "GET" and path.startswith("/git/trees/"):
            result = self.tree(path.rsplit("/", 1)[1])
            if self.mode == "extra-tree":
                result["tree"].append({"path": "other"})
            elif self.mode == "wrong-path":
                result["tree"][0]["path"] = "other.enc"
            elif self.mode == "truncated":
                result["truncated"] = True
            return httpx.Response(200, json=result)
        if method == "GET" and path.startswith("/git/blobs/"):
            sha = path.rsplit("/", 1)[1]
            data = self.blobs[sha]
            if self.mode == "overflow":
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      content=b"x" * (2 * 1024 * 1024 + 1))
            if self.mode == "duplicate-json":
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      content=b'{"sha":"a","sha":"b"}')
            content = base64.b64encode(data).decode()
            if self.mode == "wrong-blob":
                content = base64.b64encode(b"0" * len(data)).decode()
            return httpx.Response(200, json={"sha": sha, "size": len(data), "encoding": "base64",
                                             "content": "\n".join(content[i:i + 60] for i in range(0, len(content), 60))})
        if method == "POST" and path == "/git/blobs":
            assert set(body) == {"content", "encoding"} and body["encoding"] == "base64"
            data = base64.b64decode(body["content"], validate=True)
            sha = _git_sha("blob", data)
            self.blobs[sha] = data
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == "/git/trees":
            assert set(body) == {"tree"} and len(body["tree"]) == 1
            entry = body["tree"][0]
            assert entry == {"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": entry["sha"]}
            sha = _tree_sha(entry["sha"])
            self.trees[sha] = entry["sha"]
            return httpx.Response(201, json=self.tree(sha))
        if method == "POST" and path == "/git/commits":
            assert set(body) == {"message", "tree", "parents"} and body["message"] == COMMIT_MESSAGE
            assert len(body["parents"]) == 1
            parent, tree = body["parents"][0], body["tree"]
            # Synthetic immutable commit. Real service supplies object SHA.
            sha = hashlib.sha1((parent + tree).encode(), usedforsecurity=False).hexdigest()
            self.commits[sha] = (parent, tree)
            return httpx.Response(201, json={"sha": sha, "tree": {"sha": tree},
                                             "parents": [{"sha": parent}]})
        if method == "PATCH" and path == "/git/refs/" + REF_SUFFIX:
            assert set(body) == {"sha", "force"} and body["force"] is False
            self.patches += 1
            if self.commits[body["sha"]][0] != self.head:
                return httpx.Response(422, json={"message": "synthetic non-fast-forward conflict"})
            self.head = body["sha"]
            if self.mode == "lost-patch":
                raise httpx.ReadTimeout("synthetic sensitive exception")
            return httpx.Response(200, json=self.ref())
        raise AssertionError("unexpected fake endpoint")


class GitHubJournalTransportTests(unittest.TestCase):
    def adapter(self, fixture, operation=None, predecessor=None, **changes):
        operation = operation or claim()
        predecessor = predecessor or pin(fixture.record())
        client = httpx.Client(transport=httpx.MockTransport(fixture), trust_env=False)
        self.addCleanup(client.close)
        proof = VerifiedGitHubJournalWriter(
            scope=SCOPE, predecessor=predecessor, claim=operation,
            token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), proof_sha256="a" * 64,
            bound_transport=client._transport, writer_id="123", repository_private=False,
            verified_at=NOW, expires_at=NOW + timedelta(minutes=4), protected_ref_verified=True,
            no_force_delete_verified=True, exclusive_writer_verified=True, contents_write_verified=True,
            continuity_verified=True, transport_policy_verified=True,
        )
        return GitHubJournalTransport(proof=replace(proof, **changes), token=TOKEN, client=client, clock=lambda: NOW)

    def test_exact_git_objects_one_nonforce_update_and_readback(self):
        fixture = GitFixture()
        operation = claim()
        predecessor = pin(fixture.record())
        adapter = self.adapter(fixture, operation, predecessor)
        journal = SharedTransferJournal(SCOPE, KEY, adapter)
        result = journal.consume(pin=predecessor, claim=operation, evidence=EVIDENCE, now=NOW)
        self.assertIsNotNone(result)
        self.assertEqual(fixture.patches, 1)
        self.assertEqual([method for method, _, _ in fixture.calls],
                         ["GET"] * 5 + ["POST"] * 3 + ["PATCH"] + ["GET"] * 4)
        self.assertEqual(len(_decode_state(fixture.record(), SCOPE, KEY, NOW).debits), 1)
        n = len(fixture.calls)
        self.assertIsNone(journal.consume(pin=predecessor, claim=operation, evidence=EVIDENCE, now=NOW))
        self.assertEqual(len(fixture.calls), n)

    def test_no_writer_scope_or_pin_authority_zero_http(self):
        for changes in (
            {"protected_ref_verified": False}, {"no_force_delete_verified": False},
            {"exclusive_writer_verified": False}, {"contents_write_verified": False},
            {"continuity_verified": False}, {"transport_policy_verified": False},
            {"token_sha256": "f" * 64}, {"expires_at": NOW},
            {"claim": claim("9999", "manual")}, {"scope": replace(SCOPE, ref="refs/heads/other")},
        ):
            fixture = GitFixture()
            adapter = self.adapter(fixture, **changes)
            result = SharedTransferJournal(SCOPE, KEY, adapter).consume(
                pin=pin(fixture.record()), claim=claim(), evidence=EVIDENCE, now=NOW)
            self.assertIsNone(result)
            self.assertEqual(fixture.calls, [])
        fixture = GitFixture()
        adapter = self.adapter(fixture)
        self.assertIsNone(SharedTransferJournal(SCOPE, KEY, adapter).consume(
            pin=replace(pin(fixture.record()), ciphertext_sha256="e" * 64),
            claim=claim(), evidence=EVIDENCE, now=NOW))
        self.assertEqual(fixture.calls, [])

    def test_ambient_client_auth_cookie_hook_and_foreign_scope_denied(self):
        for mode in ("authorization", "cookie", "hook"):
            fixture = GitFixture()
            adapter = self.adapter(fixture)
            if mode == "authorization":
                adapter._client.headers["Authorization"] = "untrusted"
            elif mode == "cookie":
                adapter._client.cookies.set("untrusted", "fixture")
            else:
                adapter._client.event_hooks["request"].append(lambda _: None)
            self.assertIsNone(SharedTransferJournal(SCOPE, KEY, adapter).consume(
                pin=pin(fixture.record()), claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertEqual(fixture.calls, [])

    def test_malformed_identity_content_and_redirect_stop_before_write(self):
        for mode in ("redirect", "wrong-parent", "extra-tree", "wrong-path", "truncated", "wrong-blob",
                     "overflow", "duplicate-json"):
            fixture = GitFixture(mode)
            adapter = self.adapter(fixture)
            self.assertIsNone(SharedTransferJournal(SCOPE, KEY, adapter).consume(
                pin=pin(fixture.record()), claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertTrue(fixture.calls)
            self.assertTrue(all(method == "GET" for method, _, _ in fixture.calls))
            self.assertEqual(fixture.patches, 0)
            with self.assertRaisesRegex(GitHubJournalHeld, "^protected journal transport held$") as err:
                adapter.read_head(SCOPE)
            self.assertNotIn(TOKEN, str(err.exception))

    def test_uncertain_patch_and_post_update_readback_no_permit_no_replay(self):
        for mode in ("lost-patch", "readback-denied"):
            fixture = GitFixture(mode)
            predecessor = pin(fixture.record())
            adapter = self.adapter(fixture)
            self.assertIsNone(SharedTransferJournal(SCOPE, KEY, adapter).consume(
                pin=predecessor, claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertEqual(fixture.patches, 1)
            self.assertEqual(len(_decode_state(fixture.record(), SCOPE, KEY, NOW).debits), 1)
            fixture.mode = None
            fresh_pin = pin(fixture.record())
            second = self.adapter(fixture, predecessor=fresh_pin)
            self.assertIsNone(SharedTransferJournal(SCOPE, KEY, second).consume(
                pin=fresh_pin, claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertEqual(fixture.patches, 1)

    def test_competing_siblings_nonforce_one_permit_only(self):
        fixture = GitFixture(barrier=Barrier(2))
        predecessor = pin(fixture.record())
        operations = [claim("8001", "manual"), claim("8002", "maintenance")]
        adapters = [self.adapter(fixture, operation, predecessor) for operation in operations]

        def consume(pair):
            operation, adapter = pair
            return SharedTransferJournal(SCOPE, KEY, adapter).consume(
                pin=predecessor, claim=operation, evidence=EVIDENCE, now=NOW)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(consume, zip(operations, adapters)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(fixture.patches, 2)
        self.assertEqual(len(_decode_state(fixture.record(), SCOPE, KEY, NOW).debits), 1)

    def test_ref_rollback_against_independent_pin_no_foreign_object_read(self):
        fixture = GitFixture()
        before = fixture.head
        adapter = self.adapter(fixture)
        self.assertIsNotNone(SharedTransferJournal(SCOPE, KEY, adapter).consume(
            pin=pin(fixture.record()), claim=claim(), evidence=EVIDENCE, now=NOW))
        latest = pin(fixture.record())
        fixture.head = before
        fixture.calls.clear()
        new_claim = claim("8003", "manual")
        new_adapter = self.adapter(fixture, new_claim, latest)
        self.assertIsNone(SharedTransferJournal(SCOPE, KEY, new_adapter).consume(
            pin=latest, claim=new_claim, evidence=EVIDENCE, now=NOW))
        self.assertEqual([(method, path) for method, path, _ in fixture.calls],
                         [("GET", ""), ("GET", "/git/ref/" + REF_SUFFIX)])
