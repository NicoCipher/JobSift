"""Protected one-shot Neon genesis composition; no installed authority issuer.

Only an independently authenticated, owner-approved host may supply the gate
and reconciliation. Runtime inputs, environment variables, and public Git
metadata are not such an issuer. The meter is metadata, not billed telemetry
freshness; a complete independent reconciliation must follow the one GET.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Lock
from typing import Protocol

from job_scout.neon_github_genesis_transport import (
    GitHubGenesisTransport,
    VerifiedGitHubGenesisWriter,
)
from job_scout.neon_transfer_budget import TransferEvidence, _hex, _utc
from job_scout.neon_transfer_genesis import (
    GenesisWitness,
    NeonTransferGenesis,
    PinnedGenesisHead,
    _genesis_pin_valid,
    _witness_valid,
    genesis_evidence_digest,
)
from job_scout.neon_transfer_journal import (
    SOURCE_REPOSITORY_ID,
    JournalScope,
    _dedicated_scope,
    _scope_valid,
)

NEON_METER_SECRET_NAME = "NEON_API_KEY"


@dataclass(frozen=True)
class ProtectedGenesisGate:
    """Externally established and consumed exact owner/run/rules/app approval."""

    scope: JournalScope = field(repr=False)
    initial_head: PinnedGenesisHead
    approval_sha256: str = field(repr=False)
    source_repository_id: str
    event_name: str
    run_attempt: int
    run_id: int = field(repr=False)
    head_sha: str
    writer_id: str = field(repr=False)
    provider_cap_bytes: int
    pinned_rule_ids: tuple[int, ...] = field(repr=False)
    observed_rule_ids: tuple[int, ...] = field(repr=False)
    verified_at: datetime
    expires_at: datetime
    owner_run_verified: bool
    one_shot_consumed: bool
    rule_enforcement_verified: bool
    writer_exclusive_verified: bool
    distinct_key_verified: bool
    all_consumers_paused_verified: bool


@dataclass(frozen=True)
class ProtectedGenesisReconciliation:
    """Independent complete outstanding witness, bound to the actual GET."""

    gate: ProtectedGenesisGate = field(repr=False)
    evidence: TransferEvidence = field(repr=False)
    witness: GenesisWitness = field(repr=False)
    writer: VerifiedGitHubGenesisWriter = field(repr=False)


class GenesisReconciler(Protocol):
    def verify_meter_and_reconcile(self, gate, observation, now) -> ProtectedGenesisReconciliation | None: ...


def _gate_valid(gate, now):
    if type(gate) is not ProtectedGenesisGate:
        return False
    rules = gate.pinned_rule_ids
    return (
        _scope_valid(gate.scope) and _dedicated_scope(gate.scope)
        and _genesis_pin_valid(gate.initial_head) and _hex(gate.approval_sha256, 64)
        and gate.source_repository_id == SOURCE_REPOSITORY_ID and gate.event_name == "workflow_dispatch"
        and type(gate.run_attempt) is int and gate.run_attempt == 1
        and type(gate.run_id) is int and gate.run_id > 0 and _hex(gate.head_sha, 40)
        and type(gate.writer_id) is str and gate.writer_id.isascii()
        and gate.writer_id.isdecimal() and 1 <= len(gate.writer_id) <= 20 and gate.writer_id[0] != "0"
        and type(gate.provider_cap_bytes) is int and gate.provider_cap_bytes in (4_000_000_000, 4_700_000_000)
        and type(rules) is tuple and 1 <= len(rules) <= 16
        and all(type(value) is int and value > 0 for value in rules)
        and tuple(sorted(set(rules))) == rules and type(gate.observed_rule_ids) is tuple
        and all(type(value) is int for value in gate.observed_rule_ids)
        and gate.observed_rule_ids == rules
        and _utc(now) and _utc(gate.verified_at) and _utc(gate.expires_at)
        and gate.verified_at <= now < gate.expires_at <= gate.verified_at + timedelta(minutes=5)
        and all(value is True for value in (
            gate.owner_run_verified, gate.one_shot_consumed, gate.rule_enforcement_verified,
            gate.writer_exclusive_verified, gate.distinct_key_verified, gate.all_consumers_paused_verified,
        ))
    )


class ProtectedGenesisRuntime:
    """Compose the exact meter reader and encrypted genesis once. No CLI.

    ``gate`` and ``reconciler`` must be provided by a genuinely trusted host;
    no implementation is installed here. The process latch is not a durable
    owner-approval consumer; that independent prerequisite is in the gate.
    """

    def __init__(self):
        self._lock = Lock()
        self._used = False

    def initialize(self, *, gate, reconciler, meter_client, meter_api_key,
                   key, writer_token, writer_client, clock):
        with self._lock:
            if self._used:
                return None
            self._used = True
        try:
            now = clock()
            if (not _gate_valid(gate, now) or reconciler is None or type(key) is not bytes or len(key) != 32
                    or meter_client is writer_client):
                return None
            # This exact reviewed adapter is an integration dependency. No
            # fallback to another meter, paid history API or inferred zeros.
            from job_scout.neon_project_meter import read_project_transfer_observation

            observation = read_project_transfer_observation(
                meter_client, api_key=meter_api_key, clock=clock,
                expected_org_id=gate.scope.org_id, expected_project_id=gate.scope.project_id,
                expected_provider_cap_bytes=gate.provider_cap_bytes,
            )
            now = clock()
            if (not _gate_valid(gate, now) or not observation.fresh_metadata
                    or not gate.expires_at < observation.period_end):
                return None
            checked = reconciler.verify_meter_and_reconcile(gate, observation, now)
            now = clock()
            if (not _gate_valid(gate, now) or type(checked) is not ProtectedGenesisReconciliation
                    or checked.gate != gate or type(checked.evidence) is not TransferEvidence
                    or type(checked.witness) is not GenesisWitness
                    or type(checked.writer) is not VerifiedGitHubGenesisWriter):
                return None
            evidence, witness, writer = checked.evidence, checked.witness, checked.writer
            if ((evidence.org_id, evidence.project_id, evidence.period_start, evidence.period_end,
                 evidence.captured_at, evidence.metadata_updated_at, evidence.used_bytes) != (
                    observation.org_id, observation.project_id, observation.period_start, observation.period_end,
                    observation.captured_at, observation.metadata_updated_at, observation.used_bytes)
                    or not _witness_valid(gate.scope, gate.initial_head, witness, now)
                    or witness.approval_sha256 != gate.approval_sha256
                    or witness.evidence_sha256 != genesis_evidence_digest(evidence)
                    or witness.expires_at > gate.expires_at or witness.verified_at < gate.verified_at
                    or writer.witness != witness or writer.writer_id != gate.writer_id
                    or not _utc(writer.expires_at) or writer.expires_at > witness.expires_at
                    or writer.scope != gate.scope or writer.predecessor != gate.initial_head):
                return None
            transport = GitHubGenesisTransport(proof=writer, token=writer_token, client=writer_client, clock=clock)
            return NeonTransferGenesis(gate.scope, key, transport).initialize(
                pin=gate.initial_head, witness=witness, evidence=evidence, now=now,
            )
        except Exception:  # noqa: BLE001 -- no secret/provider data or retry.
            return None
