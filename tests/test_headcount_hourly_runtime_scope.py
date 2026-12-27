"""First owner-run identity is derived only from GitHub's immutable record."""
import unittest
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.headcount_hourly_runtime_scope import FIRST_PIN, verify_first_headcount_run
from job_scout.index_journal_genesis import GenesisHeld

NOW = datetime(2026, 12, 27, 12, 40, tzinfo=UTC)
HEAD = 'a' * 40
RUN = '123'
ENV = {'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': 'NicoCipher/JobSift', 'GITHUB_REPOSITORY_ID': '1356268330', 'GITHUB_REPOSITORY_OWNER_ID': '155632225', 'GITHUB_ACTOR_ID': '155632225', 'GITHUB_ACTOR': 'NicoCipher', 'GITHUB_TRIGGERING_ACTOR': 'NicoCipher', 'GITHUB_REF': 'refs/heads/main', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_WORKFLOW_REF': 'NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main', 'GITHUB_SHA': HEAD, 'GITHUB_WORKFLOW_SHA': HEAD, 'GITHUB_RUN_ID': RUN, 'GITHUB_TOKEN': 'synthetic', 'JOBSIFT_INDEX_HCL_FIRST_MODE': 'true', 'JOBSIFT_INDEX_HCL_FIRST_HEAD': HEAD, 'JOBSIFT_INDEX_HCL_FIRST_RUN_ID': RUN, 'JOBSIFT_INDEX_HCL_FIRST_PIN_HEAD': FIRST_PIN.head, 'JOBSIFT_INDEX_HCL_FIRST_PIN_PARENT': FIRST_PIN.parent, 'JOBSIFT_INDEX_HCL_FIRST_PIN_DIGEST': FIRST_PIN.ciphertext_sha256}

class ScopeTests(unittest.TestCase):

    def client(self, **changes):
        self.calls = []

        def handler(request):
            self.calls.append(request.url.path)
            if request.url.path.endswith('/runs/123'):
                return httpx.Response(200, json={'id': 123, 'run_attempt': 1, 'event': 'workflow_dispatch', 'head_branch': 'main', 'head_sha': HEAD, 'path': '.github/workflows/review-source-search.yml', 'created_at': '2026-12-27T12:31:00Z', 'repository': {'id': 1356268330}, 'actor': {'id': 155632225}, 'triggering_actor': {'id': 155632225}} | changes)
            if request.url.path.endswith('/git/ref/heads/main'):
                return httpx.Response(200, json={'ref': 'refs/heads/main', 'object': {'sha': HEAD}})
            raise AssertionError('unexpected request')
        return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)

    def test_exact_creation_hour_not_current_time(self):
        with self.client() as c:
            scope = verify_first_headcount_run(c, ENV, now=NOW)
        self.assertEqual(scope.original_hour, NOW.replace(minute=0))
        self.assertEqual(scope.predecessor, FIRST_PIN)
        self.assertEqual(len(self.calls), 2)

    def test_wrong_pin_or_context_stops_before_metadata(self):
        for changes in ({'GITHUB_RUN_ATTEMPT': '2'}, {'JOBSIFT_INDEX_HCL_FIRST_RUN_ID': '124'}, {'JOBSIFT_INDEX_HCL_FIRST_PIN_DIGEST': '0' * 64}, {'GITHUB_ACTOR_ID': '1'}):
            with self.subTest(changes=changes), self.client() as c:
                with self.assertRaises(GenesisHeld):
                    verify_first_headcount_run(c, ENV | changes, now=NOW)
                self.assertEqual(self.calls, [])

    def test_old_delayed_or_foreign_run_holds(self):
        for changes in ({'created_at': '2026-12-27T11:59:00Z'}, {'run_attempt': 2}, {'triggering_actor': {'id': 1}}, {'path': '.github/workflows/other.yml'}):
            with self.subTest(changes=changes), self.client(**changes) as c:
                with self.assertRaises(GenesisHeld):
                    verify_first_headcount_run(c, ENV, now=NOW)
                self.assertEqual(len(self.calls), 1)

    def test_exact_owner_protected_continuity_bound_to_run(self):
        import hashlib
        import json

        from job_scout.headcount_hourly_runtime_scope import (
            KEY_UPDATE_MINUTE,
            remote_continuity_fields,
            verify_first_headcount_continuity,
        )
        with self.client() as c:
            run = verify_first_headcount_run(c, ENV, now=NOW)
        fields = remote_continuity_fields(run) | {
            'key_updated_at': KEY_UPDATE_MINUTE.isoformat(),
            'metadata_checked_at': (NOW-timedelta(minutes=2)).isoformat(),
            'paid_off_checked_at': (NOW-timedelta(minutes=3)).isoformat(),
        }
        def env(value):
            raw = json.dumps(value,sort_keys=True,separators=(',',':'))
            return {'JOBSIFT_INDEX_HCL_FIRST_CONTINUITY':raw,
                    'JOBSIFT_INDEX_HCL_FIRST_CONTINUITY_SHA':hashlib.sha256(raw.encode()).hexdigest()}
        self.assertEqual(verify_first_headcount_continuity(env(fields),run,now=NOW), NOW.replace(minute=0)+timedelta(hours=1))
        for wrong in ({'run_id':124},{'no_runtime_shadow':False},{'baseline_run_id':5},
                      {'other_sources_held':False},{'no_intervening_source_run':False},
                      {'key_updated_at':NOW.isoformat()}, {'metadata_checked_at':(NOW-timedelta(minutes=31)).isoformat()},
                      {'paid_off_checked_at':(NOW+timedelta(minutes=1)).isoformat()}):
            with self.subTest(wrong=wrong), self.assertRaises(GenesisHeld):
                verify_first_headcount_continuity(env(fields|wrong),run,now=NOW)
        with self.assertRaises(GenesisHeld):
            verify_first_headcount_continuity(env(fields)|{'JOBSIFT_INDEX_HCL_FIRST_CONTINUITY_SHA':'0'*64},run,now=NOW)
