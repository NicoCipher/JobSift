"""Protected-host orchestration for a recurring source-only run.

The caller must obtain genuinely independent current account and source policy
witnesses from the existing protected environment. This module cannot issue an
owner policy, enable a scheduler, or convert manual/managed permission.
"""
from __future__ import annotations

from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_recurring_source import MAX_RECORDS, source_only_local_environment
from job_scout.headcount_source_only_verification import run_recurring_source_only
from job_scout.headcount_standing_free_only_policy import verify_standing_free_only_policy
from job_scout.headcount_standing_setup import open_standing_setup_bundle
from job_scout.index_recurring_run_scope import verify_recurring_run
from job_scout.index_recurring_standing_scope import parse_standing_source_only_policy
from job_scout.storage.shared_index_journal import IndexJournalHeld


def run_protected_source_only(*, env, raw_policy=None, policy_sha256=None, account_witness, source_witness,
                              registry, brief, journal_client, provider_client, employer_client,
                              installation_token, account_key, checkpoint_key, recipient,
                              authorize, clock, standing_free_only_raw=None, standing_free_only_sha256=None,
                              free_only_continuity=None, standing_setup_bundle=None, standing_setup_bundle_sha256=None):
    """Authenticate the original hourly trigger before any quota or source work.

    The independent authorize callback must bind the actual run, source policy,
    recipient and employer scope; it is not a workflow input or a default.
    The caller retains the ciphertext for the independently authenticated
    private recipient and exposes only aggregate counts.
    """
    try:
        clients = (journal_client, provider_client, employer_client)
        if (not source_only_local_environment() or len({id(client) for client in clients}) != 3
                or not all(_direct_client(client, client._transport) for client in clients)):
            raise IndexJournalHeld('protected source-only run held')
        run = verify_recurring_run(journal_client, env, now=clock())
        bundle_inputs=(standing_setup_bundle,standing_setup_bundle_sha256)
        if any(value is not None for value in bundle_inputs):
            if (any(value is None for value in bundle_inputs)
                    or any(value is not None for value in (raw_policy,policy_sha256,standing_free_only_raw,
                                                          standing_free_only_sha256))):
                raise IndexJournalHeld('protected source-only run held')
            raw_policy,policy_sha256,standing_free_only_raw,standing_free_only_sha256=open_standing_setup_bundle(
                standing_setup_bundle,expected_sha256=standing_setup_bundle_sha256,
                checkpoint_key=checkpoint_key,source_head=run.head)
        cost_inputs=(standing_free_only_raw,standing_free_only_sha256,free_only_continuity)
        cost=None
        if any(value is not None for value in cost_inputs):
            if any(value is None for value in cost_inputs):
                raise IndexJournalHeld('protected source-only run held')
            cost=verify_standing_free_only_policy(standing_free_only_raw,expected_sha256=standing_free_only_sha256,
                current=free_only_continuity,now=clock(),account_key=account_key,checkpoint_key=checkpoint_key,
                planned_records=MAX_RECORDS)
        scope = parse_standing_source_only_policy(
            raw_policy, expected_sha256=policy_sha256, run=run, now=clock(),
            account_key=account_key, checkpoint_key=checkpoint_key, brief=brief,
            account_witness=account_witness, source_witness=source_witness,
            registry_snapshot=registry,free_only_cost_policy=cost,
        )

        def check(actual):
            return actual is scope and authorize(run, actual, registry) is True

        return run_recurring_source_only(
            scope=scope, brief=brief, journal_client=journal_client, installation_token=installation_token,
            provider_client=provider_client, account_key=account_key, checkpoint_key=checkpoint_key,
            employer_client=employer_client, recipient=recipient, authorize=check, clock=clock,
        )
    except Exception:  # noqa: BLE001 -- no private policy, account or link data at the public boundary.
        raise IndexJournalHeld('protected source-only run held') from None
