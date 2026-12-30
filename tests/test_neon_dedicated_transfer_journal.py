"""Dedicated Neon ledger scope, distinct from source workflow and index ledger."""
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import httpx
from cryptography.exceptions import InvalidTag
from test_neon_github_journal_transport import TOKEN, GitFixture, pin
from test_neon_shared_transfer_journal import EVIDENCE, KEY, NOW, SCHEDULE, STATE, claim

from job_scout.neon_github_journal_transport import (
    DEDICATED_ROOT,
    OWNER_ID,
    GitHubJournalTransport,
    VerifiedGitHubJournalWriter,
    _git_sha,
    _tree_sha,
)
from job_scout.neon_guarded_schedule import shared_schedule_consumer
from job_scout.neon_transfer_journal import (
    DEDICATED_REF,
    DEDICATED_REPOSITORY,
    DEDICATED_REPOSITORY_ID,
    SOURCE_REPOSITORY_ID,
    JournalRecord,
    JournalScope,
    SharedTransferJournal,
    _decode_state,
    _encode_state,
)

SCOPE = JournalScope(DEDICATED_REPOSITORY_ID, DEDICATED_REPOSITORY, DEDICATED_REF, STATE.org_id, STATE.project_id)
DEDICATED_KEY = bytes([23]) * 32


class DedicatedFixture(GitFixture):
    def __init__(self, mode=None, barrier=None):
        super().__init__(mode=mode, barrier=barrier)
        sealed = _encode_state(STATE, SCOPE, self.parent, DEDICATED_KEY, NOW)
        blob = _git_sha("blob", sealed)
        tree = _tree_sha(blob)
        self.blobs, self.trees, self.commits = {blob: sealed}, {tree: blob}, {self.head: (self.parent, tree)}

    def __call__(self, request):
        assert request.url.scheme == "https" and request.url.host == "api.github.com"
        assert str(request.url).startswith(DEDICATED_ROOT) and not request.url.query
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        path = str(request.url).removeprefix(DEDICATED_ROOT)
        method = request.method
        body = json.loads(request.content) if request.content else None
        with self.lock:
            self.calls.append((method, path, body))
        if method == "PATCH" and self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            if method == "GET" and path == "":
                return httpx.Response(200, json={
                    "id": int(DEDICATED_REPOSITORY_ID) if self.mode != "foreign-repo" else int(SOURCE_REPOSITORY_ID),
                    "full_name": DEDICATED_REPOSITORY,
                    "private": self.mode == "private-repo",
                    "owner": {"id": OWNER_ID, "login": "NicoCipher"},
                })
            return self._respond(method, path, body)


class DedicatedJournalTests(unittest.TestCase):
    def adapter(self, fixture, operation=None, **changes):
        operation = operation or claim()
        client = httpx.Client(transport=httpx.MockTransport(fixture), trust_env=False)
        self.addCleanup(client.close)
        proof = VerifiedGitHubJournalWriter(
            scope=SCOPE, predecessor=pin(fixture.record()), claim=operation,
            token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), proof_sha256="a" * 64,
            bound_transport=client._transport, writer_id="123", repository_private=False,
            verified_at=NOW, expires_at=NOW + timedelta(minutes=4), protected_ref_verified=True,
            no_force_delete_verified=True, exclusive_writer_verified=True, contents_write_verified=True,
            continuity_verified=True, transport_policy_verified=True,
        )
        return GitHubJournalTransport(
            proof=replace(proof, **changes), token=TOKEN, client=client, clock=lambda: NOW,
        )

    def consume(self, fixture, operation=None, **changes):
        operation = operation or claim()
        adapter = self.adapter(fixture, operation, **changes)
        return SharedTransferJournal(SCOPE, DEDICATED_KEY, adapter).consume(
            pin=pin(fixture.record()), claim=operation, evidence=EVIDENCE, now=NOW,
        )

    def test_exact_public_dedicated_repo_source_claim_one_cas(self):
        fixture = DedicatedFixture()
        self.assertIsNotNone(self.consume(fixture))
        self.assertEqual(fixture.patches, 1)
        self.assertEqual([method for method, _, _ in fixture.calls],
                         ["GET"] * 5 + ["POST"] * 3 + ["PATCH"] + ["GET"] * 4)
        self.assertEqual(len(_decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW).debits), 1)
        self.assertIsNone(self.consume(fixture))
        self.assertEqual(fixture.patches, 1)

    def test_existing_schedule_consumer_returns_source_bound_reservation(self):
        fixture = DedicatedFixture()
        parameters = hashlib.sha256(json.dumps(
            [SCHEDULE.max_lag_hours, SCHEDULE.check_auto_proof_receipts], separators=(",", ":"),
        ).encode()).hexdigest()
        operation = replace(claim(), parameters_sha256=parameters)
        predecessor = pin(fixture.record())
        adapter = self.adapter(fixture, operation)
        callback = shared_schedule_consumer(
            expected=SCHEDULE, journal=SharedTransferJournal(SCOPE, DEDICATED_KEY, adapter),
            predecessor=predecessor, evidence=EVIDENCE,
        )
        receipt = callback(SCHEDULE, NOW)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.envelope.repository_id, SOURCE_REPOSITORY_ID)
        self.assertEqual(receipt.reserved_bytes, SCHEDULE.operation_ceiling_bytes)
        self.assertEqual(fixture.patches, 1)

    def test_source_and_dedicated_claims_not_interchangeable(self):
        fixture = DedicatedFixture()
        self.assertIsNone(self.consume(fixture, replace(claim(), repository_id=DEDICATED_REPOSITORY_ID)))
        self.assertEqual(fixture.calls, [])
        self.assertIsNone(self.consume(fixture, repository_private=True))
        self.assertEqual(fixture.calls, [])
        self.assertIsNone(self.consume(fixture, scope=replace(SCOPE, ref="refs/heads/jobsift-index-ledger")))
        self.assertEqual(fixture.calls, [])
        for mode in ("foreign-repo", "private-repo"):
            fixture = DedicatedFixture(mode=mode)
            self.assertIsNone(self.consume(fixture))
            self.assertEqual([(method, path) for method, path, _ in fixture.calls], [("GET", "")])

    def test_different_key_and_ref_ciphertext_held(self):
        fixture = DedicatedFixture()
        record = fixture.record()
        with self.assertRaises(InvalidTag):
            _decode_state(record, SCOPE, KEY, NOW)
        with self.assertRaises(ValueError):
            _decode_state(record, replace(SCOPE, ref="refs/heads/jobsift-index-ledger"), DEDICATED_KEY, NOW)
        # Even the same input key cannot translate earlier source fixture
        # ciphertext to a dedicated repository/ref.
        old = GitFixture().record()
        with self.assertRaises(InvalidTag):
            _decode_state(JournalRecord(old.head_sha, old.parent_sha, old.ciphertext), SCOPE, KEY, NOW)

    def test_uncertain_update_retains_debit_no_permit(self):
        fixture = DedicatedFixture(mode="lost-patch")
        self.assertIsNone(self.consume(fixture))
        self.assertEqual(fixture.patches, 1)
        self.assertEqual(len(_decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW).debits), 1)
        fixture.mode = None
        self.assertIsNone(self.consume(fixture))
        self.assertEqual(fixture.patches, 1)

    def test_concurrent_siblings_one_winner(self):
        fixture = DedicatedFixture(barrier=Barrier(2))
        predecessor = pin(fixture.record())
        operations = [claim("8801", "manual"), claim("8802", "maintenance")]
        adapters = [self.adapter(fixture, operation) for operation in operations]

        def consume(pair):
            operation, adapter = pair
            return SharedTransferJournal(SCOPE, DEDICATED_KEY, adapter).consume(
                pin=predecessor, claim=operation, evidence=EVIDENCE, now=NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            receipts = list(workers.map(consume, zip(operations, adapters)))
        self.assertEqual(sum(receipt is not None for receipt in receipts), 1)
        self.assertEqual(fixture.patches, 2)
        self.assertEqual(len(_decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW).debits), 1)


if __name__ == "__main__":
    unittest.main()
