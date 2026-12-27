"""No-network proof of the distinct direct transport and scoped proof gate."""
import hashlib
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import httpx
from job_scout.storage.shared_index_github_hosted import IndexGitHubHostedTransport, VerifiedIndexHostedWriter
from job_scout.storage.shared_index_journal import IndexCheckpointPin, IndexJournalHeld
NOW = datetime(2026, 12, 27, 12, 30, tzinfo=UTC)
PIN = IndexCheckpointPin('a' * 40, 'b' * 40, 'c' * 64)
TOKEN = 'ghs_synthetic_only'

def proof(client):
    return VerifiedIndexHostedWriter(PIN, 'charge', 123, 'd' * 40, hashlib.sha256(TOKEN.encode()).hexdigest(), client._transport, NOW, NOW + timedelta(minutes=3), True, True, True)

def adapter(client, attestation):
    return IndexGitHubHostedTransport(proof=attestation, token=TOKEN, client=client, clock=lambda: NOW)

class HostedGate(unittest.TestCase):

    def test_direct_no_retry_tls_gate_no_http(self):
        with httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False, follow_redirects=False) as c:
            self.assertTrue(adapter(c, proof(c)).authorize_checkpoint(PIN, operation='charge'))
            for p in (replace(proof(c), exact_owner_run_verified=False), replace(proof(c), protected_lineage_verified=False), replace(proof(c), exact_installation_scope_verified=False), replace(proof(c), run_id=True), replace(proof(c), token_sha256='e' * 64)):
                with self.assertRaises(IndexJournalHeld):
                    adapter(c, p).authorize_checkpoint(PIN, operation='charge')
            with self.assertRaises(IndexJournalHeld):
                adapter(c, proof(c)).authorize_checkpoint(IndexCheckpointPin('e' * 40, 'b' * 40, 'c' * 64), operation='charge')

    def test_mock_or_unsafe_direct_transport_holds(self):
        transports = (httpx.MockTransport(lambda _: self.fail('request prohibited')), httpx.HTTPTransport(retries=1, verify=True), httpx.HTTPTransport(retries=0, verify=False))
        for t in transports:
            with self.subTest(transport=type(t)), httpx.Client(transport=t, trust_env=False, follow_redirects=False) as c:
                with self.assertRaises(IndexJournalHeld):
                    adapter(c, proof(c)).authorize_checkpoint(PIN, operation='charge')
        with httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False, follow_redirects=True) as c:
            with self.assertRaises(IndexJournalHeld):
                adapter(c, proof(c)).authorize_checkpoint(PIN, operation='charge')
