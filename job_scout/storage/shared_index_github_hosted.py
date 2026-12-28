"""Protected first journal transaction, reusing the exact Git-object core.

Only the separate trusted hosted caller may construct this proof after verifying
its owner-approved run, dedicated App installation and independent predecessor.
No credential loader, scheduler, provider request or authority issuer lives here.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from job_scout.neon_github_journal_transport import GitHubJournalTransport
from job_scout.storage.shared_index_github_fixture import (
    APP_ID,
    INSTALLATION_ID,
    OWNER_ID,
    PROOF_TTL,
    _IndexGitHubJournalCore,
)
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointPin,
    _sha,
)


@dataclass(frozen=True)
class VerifiedIndexHostedWriter:
    """Trusted protected-run attestation, not a source admission or a token issuer."""

    predecessor: IndexCheckpointPin
    operation: str
    run_id: int
    run_head: str
    token_sha256: str = field(repr=False)
    bound_transport: httpx.BaseTransport = field(repr=False, compare=False)
    verified_at: datetime
    expires_at: datetime
    exact_owner_run_verified: bool
    exact_installation_scope_verified: bool
    protected_lineage_verified: bool
    repository_id: str = REPOSITORY_ID
    app_id: str = APP_ID
    installation_id: str = INSTALLATION_ID
    exact_ref: str = JOURNAL_REF
    owner_id: int = OWNER_ID


@dataclass(frozen=True)
class VerifiedIndexResetMigrationWriter(VerifiedIndexHostedWriter):
    """Separate protected owner reset-only receipt, never ordinary source authority."""
    reset_witness: object = field(default=None, repr=False)


class IndexGitHubHostedTransport(_IndexGitHubJournalCore):
    """Shared transaction core with a separate real direct-transport gate."""

    def __init__(self, *, proof: VerifiedIndexHostedWriter, token: str,
                 client: httpx.Client, clock: Callable[[], datetime]):
        super().__init__(proof=proof, token=token, client=client, clock=clock)

    def _client_valid(self):
        # Reuse the existing direct TLS/no-retry validation, but never admit
        # the separate MockTransport through this real-runtime class.
        return (type(self._client) is httpx.Client and type(self._client._transport) is httpx.HTTPTransport
                and not self._client.is_closed and GitHubJournalTransport._client_valid(self))

    def authorize_checkpoint(self, pin, *, operation):
        try:
            proof = self._proof
            normal = (type(proof) is VerifiedIndexHostedWriter
                      and operation in {"charge", "settle", "bootstrap_charge", "bootstrap_settle"})
            reset = False
            if type(proof) is VerifiedIndexResetMigrationWriter and operation == "migrate_v2_after_reset":
                from job_scout.headcount_daily_bootstrap import VerifiedBootstrapReset
                from job_scout.storage.shared_index_journal import ConfirmedQuotaSettlement
                from job_scout.storage.shared_index_reset_migration import (
                    VerifiedResetMigrationWitness,
                )
                witness = proof.reset_witness
                reset = (type(witness) is VerifiedResetMigrationWitness and witness.predecessor == pin
                         and _sha(witness.source_continuity_sha256,64) and _sha(witness.account_key_sha256,64)
                         and type(witness.bootstrap) is VerifiedBootstrapReset
                         and witness.bootstrap.account_key_sha256 == witness.account_key_sha256
                         and witness.bootstrap.charge_head == pin.parent
                         and type(witness.bootstrap.settlement) is ConfirmedQuotaSettlement
                         and witness.bootstrap.settlement.checkpoint_head == pin.head
                         and witness.bootstrap.settlement.settled_count == 1
                         and witness.bootstrap.settlement.held_count == 0
                         and witness.bootstrap.settlement.admission_authority is False
                         and witness.bootstrap.observed_at <= witness.verified_at <= proof.verified_at
                         < proof.expires_at <= witness.expires_at
                         and proof.verified_at.tzinfo is UTC and proof.verified_at.date().isoformat() == "2027-01-01"
                         and all(flag is True for flag in (witness.all_non_headcount_sources_held,
                             witness.no_unjournaled_new_month_usage,witness.no_unresolved_prior_egress)))
            if (self._phase != "new" or not (normal or reset)
                    or type(pin) is not IndexCheckpointPin or type(proof.predecessor) is not IndexCheckpointPin
                    or pin != proof.predecessor or not _sha(pin.head, 40) or not _sha(pin.parent, 40)
                    or pin.head in {pin.parent, INITIAL_README_HEAD} or not _sha(pin.ciphertext_sha256, 64)
                    or operation != proof.operation
                    or type(proof.run_id) is not int or not 1 <= proof.run_id < 10**20 or not _sha(proof.run_head, 40)
                    or proof.repository_id != REPOSITORY_ID or proof.app_id != APP_ID
                    or proof.installation_id != INSTALLATION_ID or proof.exact_ref != JOURNAL_REF
                    or type(proof.owner_id) is not int or proof.owner_id != OWNER_ID
                    or proof.exact_owner_run_verified is not True or proof.exact_installation_scope_verified is not True
                    or proof.protected_lineage_verified is not True
                    or type(self._token) is not str or not re.fullmatch(r"ghs_[!-~]{1,508}", self._token)
                    or not _sha(proof.token_sha256, 64)
                    or not hmac.compare_digest(hashlib.sha256(self._token.encode()).hexdigest(), proof.token_sha256)
                    or type(proof.verified_at) is not datetime or proof.verified_at.tzinfo is not UTC
                    or type(proof.expires_at) is not datetime or proof.expires_at.tzinfo is not UTC
                    or not proof.verified_at < proof.expires_at <= proof.verified_at + PROOF_TTL
                    or not self._client_valid()):
                self._hold()
            self._check_clock()
            self._phase = "authorized"
            return True
        except Exception:  # noqa: BLE001 -- static hold, no provider or secret details.
            self._hold()

    def validate_reset_migration_witness(self, witness):
        if (self._phase != "observed" or type(self._proof) is not VerifiedIndexResetMigrationWriter
                or witness is not self._proof.reset_witness):
            self._hold()
        self._check_clock()
        return True
