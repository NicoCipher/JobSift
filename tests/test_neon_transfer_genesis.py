"""Exact README-root owner scope, fresh nonzero meter, and one encrypted CAS."""
import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import httpx
from test_neon_dedicated_transfer_journal import DEDICATED_KEY, SCOPE, DedicatedFixture
from test_neon_github_journal_transport import TOKEN
from test_neon_shared_transfer_journal import EVIDENCE, NOW

from job_scout.neon_github_genesis_transport import (
    GitHubGenesisTransport,
    VerifiedGitHubGenesisWriter,
)
from job_scout.neon_transfer_genesis import (
    INITIAL_BLOB_SHA,
    INITIAL_HEAD_SHA,
    INITIAL_TREE_SHA,
    GenesisWitness,
    NeonTransferGenesis,
    PinnedGenesisHead,
    genesis_evidence_digest,
)
from job_scout.neon_transfer_journal import _decode_state

PIN = PinnedGenesisHead(INITIAL_HEAD_SHA, INITIAL_TREE_SHA)


class GenesisFixture(DedicatedFixture):
    def __init__(self, mode=None, barrier=None):
        super().__init__(mode=mode, barrier=barrier)
        self.head = PIN.head_sha
        self.blobs, self.trees, self.commits = {}, {}, {PIN.head_sha: (None, INITIAL_TREE_SHA)}

    def _respond(self, method, path, body):
        if method == "GET" and path == "/git/commits/" + PIN.head_sha:
            return httpx.Response(200, json={
                "sha": PIN.head_sha, "tree": {"sha": INITIAL_TREE_SHA},
                "parents": [{"sha": "b" * 40}] if self.mode == "nonroot" else [],
            })
        if method == "GET" and path == "/git/trees/" + INITIAL_TREE_SHA:
            entry = {"path": "README.md", "mode": "100644", "type": "blob", "sha": INITIAL_BLOB_SHA}
            if self.mode == "wrong-blob":
                entry["sha"] = "b" * 40
            if self.mode == "wrong-path":
                entry["path"] = "OTHER.md"
            if self.mode == "wrong-mode":
                entry["mode"] = "100755"
            if self.mode == "wrong-type":
                entry["type"] = "tree"
            entries = [entry, {"path": "unexpected.enc"}] if self.mode == "nonempty" else [entry]
            return httpx.Response(200, json={
                "sha": INITIAL_TREE_SHA, "truncated": self.mode == "truncated",
                "tree": [] if self.mode == "empty" else entries,
            })
        return super()._respond(method, path, body)


def witness(evidence=EVIDENCE):
    return GenesisWitness(
        SCOPE, PIN, "1" * 64, genesis_evidence_digest(evidence),
        True, True, True, True, NOW, NOW + timedelta(minutes=4),
    )


class GenesisTests(unittest.TestCase):
    def adapter(self, fixture, authorization, **changes):
        client = httpx.Client(transport=httpx.MockTransport(fixture), trust_env=False)
        self.addCleanup(client.close)
        proof = VerifiedGitHubGenesisWriter(
            scope=SCOPE, predecessor=PIN, witness=authorization,
            token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), proof_sha256="a" * 64,
            bound_transport=client._transport, writer_id="123", repository_private=False,
            verified_at=NOW, expires_at=NOW + timedelta(minutes=3),
            protected_ref_verified=True, no_force_delete_verified=True,
            exclusive_writer_verified=True, contents_write_verified=True,
            continuity_verified=True, transport_policy_verified=True,
        )
        return GitHubGenesisTransport(
            proof=replace(proof, **changes), token=TOKEN, client=client, clock=lambda: NOW,
        )

    def initialize(self, fixture, evidence=EVIDENCE, authorization=None, **changes):
        authorization = authorization or witness(evidence)
        adapter = self.adapter(fixture, authorization, **changes)
        return NeonTransferGenesis(SCOPE, DEDICATED_KEY, adapter).initialize(
            pin=PIN, witness=authorization, evidence=evidence, now=NOW,
        )

    def test_fresh_nonzero_floors_one_confirmed_genesis_no_permit(self):
        fixture = GenesisFixture()
        confirmed = self.initialize(fixture)
        self.assertIsNotNone(confirmed)
        self.assertEqual(fixture.patches, 1)
        self.assertEqual([method for method, _, _ in fixture.calls],
                         ["GET"] * 4 + ["POST"] * 3 + ["PATCH"] + ["GET"] * 4)
        state = _decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW)
        self.assertEqual(state.provider_used_floor, EVIDENCE.used_bytes)
        self.assertEqual(state.external_outstanding_floor, EVIDENCE.outstanding_bytes)
        self.assertEqual(state.debits, ())
        self.assertEqual(confirmed.predecessor.head_sha, fixture.head)
        self.assertEqual(confirmed.predecessor.parent_sha, PIN.head_sha)
        self.assertFalse(hasattr(confirmed, "reserved_bytes"))
        self.assertIsNone(self.initialize(fixture))
        self.assertEqual(fixture.patches, 1)

    def test_overcap_observation_represented_without_admission(self):
        fixture = GenesisFixture()
        evidence = replace(EVIDENCE, used_bytes=4_700_000_000)
        self.assertIsNotNone(self.initialize(fixture, evidence=evidence))
        state = _decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW)
        self.assertEqual(state.provider_used_floor, 4_700_000_000)
        self.assertEqual(state.external_outstanding_floor, EVIDENCE.outstanding_bytes)
        self.assertEqual(state.debits, ())

    def test_missing_or_stale_reconciliation_zero_requests(self):
        for evidence in (
            replace(EVIDENCE, outstanding_complete=False), replace(EVIDENCE, other_consumers_accounted=False),
            replace(EVIDENCE, captured_at=NOW - timedelta(minutes=20), metadata_updated_at=NOW - timedelta(minutes=20)),
        ):
            fixture = GenesisFixture()
            self.assertIsNone(self.initialize(fixture, evidence=evidence))
            self.assertEqual(fixture.calls, [])
        for authorization in (
            replace(witness(), prior_reservations_reconciled=False),
            replace(witness(), no_previous_neon_ledger_verified=False),
            replace(witness(), all_consumers_paused_verified=False),
            replace(witness(), outstanding_complete_verified=False),
            replace(witness(), evidence_sha256="b" * 64),
            replace(witness(), verified_at=NOW - timedelta(seconds=1)),
        ):
            fixture = GenesisFixture()
            self.assertIsNone(self.initialize(fixture, authorization=authorization))
            self.assertEqual(fixture.calls, [])

    def test_exact_root_and_public_scope_only(self):
        for mode in ("private-repo", "foreign-repo", "nonroot", "nonempty", "truncated",
                     "wrong-blob", "wrong-path", "wrong-mode", "wrong-type", "empty"):
            fixture = GenesisFixture(mode)
            self.assertIsNone(self.initialize(fixture))
            self.assertTrue(fixture.calls)
            self.assertEqual(fixture.patches, 0)
            self.assertTrue(all(method == "GET" for method, _, _ in fixture.calls))
        for changes in (
            {"predecessor": PinnedGenesisHead("c" * 40, INITIAL_TREE_SHA)},
            {"predecessor": PinnedGenesisHead(INITIAL_HEAD_SHA, "b" * 40)},
            {"protected_ref_verified": False}, {"no_force_delete_verified": False},
            {"exclusive_writer_verified": False}, {"repository_private": True},
            {"expires_at": NOW + timedelta(minutes=5)},
        ):
            fixture = GenesisFixture()
            self.assertIsNone(self.initialize(fixture, **changes))
            self.assertEqual(fixture.calls, [])

    def test_lost_ack_holds_and_no_second_genesis(self):
        fixture = GenesisFixture(mode="lost-patch")
        self.assertIsNone(self.initialize(fixture))
        self.assertEqual(fixture.patches, 1)
        self.assertEqual(_decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW).provider_used_floor, EVIDENCE.used_bytes)
        fixture.mode = None
        self.assertIsNone(self.initialize(fixture))
        self.assertEqual(fixture.patches, 1)

    def test_competing_genesis_one_confirmed_child_only(self):
        fixture = GenesisFixture(barrier=Barrier(2))
        authorization = witness()
        adapters = [self.adapter(fixture, authorization) for _ in range(2)]

        def initialize(adapter):
            return NeonTransferGenesis(SCOPE, DEDICATED_KEY, adapter).initialize(
                pin=PIN, witness=authorization, evidence=EVIDENCE, now=NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(initialize, adapters))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(fixture.patches, 2)
        state = _decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW)
        self.assertEqual(state.debits, ())
        self.assertEqual(state.external_outstanding_floor, EVIDENCE.outstanding_bytes)


if __name__ == "__main__":
    unittest.main()
