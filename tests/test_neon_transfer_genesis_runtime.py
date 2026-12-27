"""Actual one-GET meter + existing encrypted genesis; all providers synthetic."""
import hashlib
import json
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import httpx
from test_neon_dedicated_transfer_journal import DEDICATED_KEY, SCOPE
from test_neon_github_journal_transport import TOKEN
from test_neon_shared_transfer_journal import EVIDENCE, NOW
from test_neon_transfer_genesis import PIN, GenesisFixture, witness

from job_scout.neon_github_genesis_transport import VerifiedGitHubGenesisWriter
from job_scout.neon_transfer_genesis_runtime import (
    ProtectedGenesisGate,
    ProtectedGenesisReconciliation,
    ProtectedGenesisRuntime,
)
from job_scout.neon_transfer_journal import _decode_state


class RuntimeTests(unittest.TestCase):
    def exercise(self, *, gate_change=None, evidence_change=None, stale=False, missing=False, at=NOW):
        gate = ProtectedGenesisGate(
            SCOPE, PIN, '1' * 64, '1356268330', 'workflow_dispatch', 1, 123, 'a' * 40, '456', 4_700_000_000, (123, 456), (123, 456),
            at, at + timedelta(minutes=4), True, True, True, True, True, True,
        )
        gate = replace(gate, **(gate_change or {}))
        fixture = GenesisFixture()
        meter_calls = []
        reconcile_calls = []
        payload = {'project': {
            'id': SCOPE.project_id, 'org_id': SCOPE.org_id, 'data_transfer_bytes': EVIDENCE.used_bytes,
            'consumption_period_start': EVIDENCE.period_start.isoformat(),
            'consumption_period_end': EVIDENCE.period_end.isoformat(),
            'updated_at': (at - timedelta(minutes=31) if stale else at).isoformat(),
            'settings': {'quota': {'data_transfer_bytes': 4_700_000_000}},
        }}

        def respond(_transport, request):
            meter_calls.append((request.method, str(request.url)))
            return httpx.Response(200, headers={'content-type': 'application/json'},
                                  stream=httpx.ByteStream(json.dumps(payload).encode()))

        with httpx.Client(transport=httpx.MockTransport(fixture), trust_env=False) as writer_client:
            class Reconciler:
                def verify_meter_and_reconcile(self, exact_gate, observation, now):
                    reconcile_calls.append(observation)
                    evidence = replace(EVIDENCE, captured_at=at, metadata_updated_at=at, **(evidence_change or {}))
                    proof_witness = replace(witness(evidence), verified_at=at, expires_at=gate.expires_at)
                    writer = VerifiedGitHubGenesisWriter(
                        SCOPE, PIN, proof_witness, hashlib.sha256(TOKEN.encode()).hexdigest(), 'b' * 64,
                        writer_client._transport, gate.writer_id, False, at, min(gate.expires_at, at + timedelta(minutes=3)),
                        True, True, True, True, True, True,
                    )
                    return ProtectedGenesisReconciliation(exact_gate, evidence, proof_witness, writer)

            with patch.object(httpx.HTTPTransport, 'handle_request', respond), \
                    httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as meter_client:
                runtime = ProtectedGenesisRuntime()
                args = {'gate': gate, 'reconciler': None if missing else Reconciler(), 'meter_client': meter_client,
                        'meter_api_key': 'synthetic', 'key': DEDICATED_KEY, 'writer_token': TOKEN,
                        'writer_client': writer_client, 'clock': lambda: at}
                result = runtime.initialize(**args)
                self.assertIsNone(runtime.initialize(**args))
        return result, fixture, meter_calls, reconcile_calls

    def test_exact_meter_and_reconciliation_one_encrypted_commit(self):
        result, fixture, calls, reconciled = self.exercise()
        self.assertIsNotNone(result)
        self.assertEqual(calls, [('GET', 'https://console.neon.tech/api/v2/projects/' + SCOPE.project_id)])
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(fixture.patches, 1)
        state = _decode_state(fixture.record(), SCOPE, DEDICATED_KEY, NOW)
        self.assertEqual(state.external_outstanding_floor, EVIDENCE.outstanding_bytes)
        self.assertEqual(state.provider_used_floor, EVIDENCE.used_bytes)
        self.assertEqual(state.debits, ())

    def test_missing_owner_rules_or_issuer_zero_calls(self):
        for changes in ({'one_shot_consumed': False}, {'run_attempt': 2}, {'source_repository_id': '1513611073'},
                        {'event_name': 'schedule'}, {'observed_rule_ids': (123,)},
                        {'observed_rule_ids': (123, True)}, {'rule_enforcement_verified': False},
                        {'distinct_key_verified': False}, {'all_consumers_paused_verified': False}):
            result, fixture, calls, reconciled = self.exercise(gate_change=changes)
            self.assertIsNone(result)
            self.assertEqual((fixture.calls, calls, reconciled), ([], [], []))
        result, fixture, calls, reconciled = self.exercise(missing=True)
        self.assertIsNone(result)
        self.assertEqual((fixture.calls, calls, reconciled), ([], [], []))

    def test_stale_or_incomplete_or_changed_observation_no_git(self):
        for options in ({'stale': True}, {'evidence_change': {'outstanding_complete': False}},
                        {'evidence_change': {'telemetry_confirmed': False}},
                        {'evidence_change': {'used_bytes': EVIDENCE.used_bytes - 1}}):
            result, fixture, calls, _ = self.exercise(**options)
            self.assertIsNone(result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(fixture.calls, [])

    def test_last_minute_gate_cannot_cross_or_reach_period_end(self):
        at = EVIDENCE.period_end - timedelta(minutes=1)
        for expiry in (EVIDENCE.period_end, EVIDENCE.period_end + timedelta(minutes=1)):
            result, fixture, calls, reconciled = self.exercise(at=at, gate_change={'expires_at': expiry})
            self.assertIsNone(result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(reconciled, [])
            self.assertEqual(fixture.calls, [])
