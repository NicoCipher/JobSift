"""Protected successor reconciliation with fictional Git objects, no network."""
import base64
import hashlib
import os
import socket
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from test_shared_index_slot_checkpoint import _seed

from job_scout import index_recurring_checkpoint as recurring
from job_scout.neon_github_journal_transport import _git_sha
from job_scout.storage.shared_index_checkpoint_encryption import seal_counter_checkpoint
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_github_fixture import _tree_sha
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    IndexCheckpointPin,
    IndexJournalHeld,
)

NOW = datetime(2027, 1, 1, 10, 1, tzinfo=UTC)


class RecurringCheckpointTests(unittest.TestCase):
    def test_descendant_only_authenticated_state(self):
        key = os.urandom(32)
        genesis = IndexCheckpointPin('a' * 40, INITIAL_README_HEAD, 'c' * 64)
        head = 'b' * 40
        ciphertext = seal_counter_checkpoint(decode_counter_checkpoint(_seed()), key=key,
            repository_id=recurring.REPOSITORY_ID, ref=recurring.JOURNAL_REF, parent=genesis.head)
        blob = _git_sha('blob', ciphertext)
        tree = _tree_sha(blob)
        rules = [{'ruleset_source_type': 'Repository', 'ruleset_source': recurring.REPOSITORY_NAME,
                  'ruleset_id': identity, 'type': kind} for identity, kind in (
                      (30622569, 'deletion'), (30622569, 'non_fast_forward'),
                      (30622569, 'required_linear_history'), (30622677, 'update'))]
        for mode in ('valid', 'floor', 'floor-stale', 'diverged', 'wrong-parent', 'tip-changed', 'missing-attestation'):
            seen = []
            def handle(_transport, request, seen=seen, mode=mode):
                self.assertEqual(request.method, 'GET')
                path = request.url.path
                seen.append(path)
                if path == recurring._PATH:
                    value = {'id': int(recurring.REPOSITORY_ID), 'full_name': recurring.REPOSITORY_NAME,
                             'private': False, 'owner': {'id': recurring.OWNER_ID}}
                elif '/rules/branches/' in path:
                    value = rules
                elif path == recurring._REF_PATH:
                    tip = 'd'*40 if mode == 'tip-changed' and seen.count(path)>1 else head
                    value = {'ref': recurring.JOURNAL_REF, 'object': {'type': 'commit', 'sha': tip}}
                elif '/compare/' in path:
                    value = {'status': 'diverged' if mode == 'diverged' else 'ahead', 'ahead_by': 1,
                             'behind_by': 0, 'total_commits': 1, 'base_commit': {'sha': genesis.head},
                             'merge_base_commit': {'sha': genesis.head}}
                elif path.endswith('/git/commits/' + head):
                    value = {'sha': head, 'tree': {'sha': tree},
                             'parents': [{'sha': 'e'*40 if mode == 'wrong-parent' else genesis.head}]}
                elif path.endswith('/git/trees/' + tree):
                    value = {'sha': tree, 'truncated': False, 'tree': [{'path': recurring.STATE_PATH,
                              'mode': '100644', 'type': 'blob', 'sha': blob, 'size': len(ciphertext)}]}
                elif path.endswith('/git/blobs/' + blob):
                    value = {'sha': blob, 'encoding': 'base64', 'size': len(ciphertext),
                             'content': base64.b64encode(ciphertext).decode()}
                else:
                    self.fail('Unexpected fake request')
                return httpx.Response(200, json=value)
            with self.subTest(mode=mode), patch.object(recurring, 'FIRST_PIN', genesis), \
                    patch.object(httpx.HTTPTransport, 'handle_request', handle), \
                    patch.object(socket.socket, 'connect', side_effect=AssertionError('no network')), \
                    httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as client:
                def call(mode=mode):
                    return recurring.resolve_recurring_predecessor(client, 'synthetic-app-token', key,
                        standing_writer_scope_verified=mode != 'missing-attestation',
                        protected_history_continuity_verified=True, clock=lambda: NOW+timedelta(days=1) if mode=='floor-stale' else NOW,
                        read_ready_floor=mode.startswith('floor'))
                if mode == 'valid':
                    self.assertEqual(call(), IndexCheckpointPin(head, genesis.head, hashlib.sha256(ciphertext).hexdigest()))
                elif mode=='floor':
                    pin,floor=call()
                    self.assertEqual(pin,IndexCheckpointPin(head,genesis.head,hashlib.sha256(ciphertext).hexdigest()))
                    self.assertEqual(floor.checkpoint_head,head)
                    self.assertEqual(floor.floor.day,NOW.date().isoformat())
                    self.assertFalse(floor.admission_authority)
                else:
                    with self.assertRaises(IndexJournalHeld):
                        call()
                    if mode == 'missing-attestation':
                        self.assertEqual(seen, [])
