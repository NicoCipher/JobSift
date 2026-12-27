"""Fixed prospective Git genesis transaction; no hosted issuer or setup."""
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from job_scout.neon_github_journal_transport import REF_SUFFIX, GitHubJournalTransport
from job_scout.neon_transfer_genesis import (
    INITIAL_BLOB_SHA,
    GenesisWitness,
    PinnedGenesisHead,
    _witness_valid,
)
from job_scout.neon_transfer_journal import JournalScope, _dedicated_scope


@dataclass(frozen=True)
class VerifiedGitHubGenesisWriter:
    """Independently issued exact new-ref and owner reconciliation proof."""
    scope: JournalScope = field(repr=False)
    predecessor: PinnedGenesisHead = field(repr=False)
    witness: GenesisWitness = field(repr=False)
    token_sha256: str = field(repr=False)
    proof_sha256: str = field(repr=False)
    bound_transport: httpx.BaseTransport = field(repr=False, compare=False)
    writer_id: str = field(repr=False)
    repository_private: bool
    verified_at: datetime
    expires_at: datetime
    protected_ref_verified: bool
    no_force_delete_verified: bool
    exclusive_writer_verified: bool
    contents_write_verified: bool
    continuity_verified: bool
    transport_policy_verified: bool


class GitHubGenesisTransport(GitHubJournalTransport):
    """Only the exact dedicated root may be initialized; reuse the child CAS."""

    def authorize_genesis(self, scope, pin, witness, now):
        try:
            proof = self._proof
            if (self._phase != "new" or type(proof) is not VerifiedGitHubGenesisWriter
                    or not _dedicated_scope(scope) or proof.scope != scope
                    or proof.repository_private is not False or proof.predecessor != pin
                    or proof.witness != witness or not _witness_valid(scope, pin, witness, now)
                    or not self._writer_attestation_valid(proof, now)
                    or not witness.verified_at <= proof.verified_at < proof.expires_at <= witness.expires_at):
                self._hold()
            self._at = now
            self._check_clock()
            self._phase = "authorized"
            return True
        except Exception:  # noqa: BLE001 -- static terminal refusal.
            self._phase = "held"
            return False

    def read_initial_head(self, scope):
        try:
            self._check_scope(scope)
            if self._phase != "authorized":
                self._hold()
            self._repository()
            pin = self._proof.predecessor
            self._reference(self._request("GET", "/git/ref/" + REF_SUFFIX), pin.head_sha)
            commit = self._request("GET", "/git/commits/" + pin.head_sha)
            if (commit.get("sha") != pin.head_sha or commit.get("parents") != []
                    or type(commit.get("tree")) is not dict or commit["tree"].get("sha") != pin.tree_sha):
                self._hold()
            tree = self._request("GET", "/git/trees/" + pin.tree_sha)
            entries = tree.get("tree")
            if (tree.get("sha") != pin.tree_sha or tree.get("truncated") is not False
                    or type(entries) is not list or len(entries) != 1
                    or type(entries[0]) is not dict):
                self._hold()
            entry = entries[0]
            if (entry.get("path") != "README.md" or entry.get("mode") != "100644"
                    or entry.get("type") != "blob" or entry.get("sha") != INITIAL_BLOB_SHA):
                self._hold()
            self._observed = pin
            self._phase = "observed"
            return pin
        except Exception:  # noqa: BLE001 -- missing/foreign/nonempty is never genesis.
            self._hold()

    def read_head(self, scope):
        if self._phase != "advanced":
            self._hold()
        # The ordinary encrypted record reader checks exact child parent,
        # one-entry tree, blob digest and ref after the nonforce CAS.
        return super().read_head(scope)
