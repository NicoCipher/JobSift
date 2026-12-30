"""Disposable native provider and journal replay of the first protected source."""
import base64
import hashlib
import json
import os
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from test_shared_index_journal import JournalFixture
from test_shared_index_slot_checkpoint import _seed

from job_scout import headcount_first_journal_run as runner
from job_scout import headcount_hourly_runtime_scope as scope
from job_scout import private_link_report as crypto
from job_scout.domain.models import SearchBrief
from job_scout.headcount_usage_fields import _month_reset
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_delivery_evidence import open_private_delivery_evidence
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_checkpoint_encryption import seal_counter_checkpoint
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointRecord,
    IndexJournalHeld,
)
from job_scout.storage.shared_index_quota import ProviderFloor


class Fixture(JournalFixture):

    def confirmed_successor_pin(self):
        assert self.record == self.child
        return self.pin()

class FirstJournalReplay(unittest.TestCase):

    def test_one_accounted_list_and_private_candidate(self):
        now = datetime.now(UTC)
        hour = now.replace(minute=0, second=0, microsecond=0)
        key = os.urandom(32)
        with patch('test_shared_index_slot_checkpoint.NOW', now), patch('test_shared_index_slot_checkpoint._floor', return_value=ProviderFloor(now.date().isoformat(), now.strftime('%Y-%m'), 0, 0)):
            fixture = Fixture(key)
            fixture.record = IndexCheckpointRecord('a' * 40, INITIAL_README_HEAD, seal_counter_checkpoint(decode_counter_checkpoint(_seed()), key=key, repository_id=REPOSITORY_ID, ref=JOURNAL_REF, parent=INITIAL_README_HEAD))
        pin = fixture.pin()
        run = scope.VerifiedFirstHeadcountRun(12345, 'c' * 40, hour, now, pin)
        brief = SearchBrief.model_validate({'client_id': 'synthetic-first-managed-client', 'target_roles': ['Software Engineer'], 'target_market': {'countries': ['United States'], 'intent': 'must', 'unknown_policy': 'review'}, 'work_mode': {'modes': ['remote'], 'intent': 'must', 'unknown_policy': 'review'}, 'posting_freshness': {'max_age_hours': 72, 'unknown_policy': 'reject'}})
        payload = brief.model_dump(mode='json')
        fingerprint = provisioning_payload_sha256(payload)
        recipient = crypto.generate_recipient_key()
        calls = []
        url = 'https://jobs.smartrecruiters.com/Example0/7000000000-role'

        def handler(_transport, request):
            calls.append((request.url.host, request.url.path))
            if request.url.host == 'api.headcountlabs.com':
                self.assertEqual(fixture.creations, 1)
                self.assertEqual(request.url.params['limit'], '50')
                self.assertNotIn('has_application_url', request.url.params)
                self.assertIn('fields', request.url.params)
                record = {'job_id': 'synthetic-0', 'employer_name': {'state': 'known', 'value': 'Example 0'}, 'title': {'state': 'known', 'value': 'Senior Software Engineer'}, 'work_arrangement': {'state': 'known', 'value': 'remote'}, 'locations': [{'state': 'known', 'value': {'country': 'US'}}], 'currentness': 'current', 'stale': False, 'postings': [{'source': 'smartrecruiters', 'posting_status': 'listed', 'posting_url': {'state': 'known', 'value': url}, 'application_url': {'state': 'known', 'value': url + '/apply'}}]}
                headers = {'X-Data-Requests-Window': 'day', 'X-Data-Requests-Used': '1', 'X-Data-Requests-Limit': '1000', 'X-Data-Requests-Remaining': '999', 'X-Data-Records-Used': '1', 'X-Data-Records-Limit': '100000', 'X-Data-Records-Remaining': '99999', 'X-Data-Records-Charged': '1', 'X-Data-Records-Reset': _month_reset(now).strftime('%Y-%m-%dT%H:%M:%SZ'), 'content-type': 'application/json'}
                data = json.dumps({'data': [record]}).encode()
                return httpx.Response(200, headers=headers, stream=httpx.ByteStream(data))
            self.assertEqual(fixture.creations, 2)
            if request.url.host == 'api.smartrecruiters.com':
                data = {'id': '7000000000', 'name': 'Senior Software Engineer', 'active': True, 'releasedDate': (now - timedelta(hours=8)).isoformat(), 'postingUrl': url, 'applyUrl': url + '/apply', 'company': {'identifier': 'Example0', 'name': 'Example 0'}, 'location': {'country': 'us', 'remote': True, 'city': 'Remote'}, 'jobAd': {'sections': {'jobDescription': {'text': 'Remote software engineer role'}}}}
                return httpx.Response(200, json=data)
            if request.url.host == 'jobs.smartrecruiters.com':
                return httpx.Response(200, headers={'content-type': 'text/html'}, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>')
            self.fail('Unexpected request fixture host')
        with tempfile.TemporaryDirectory() as tmp:
            env = {'RUNNER_TEMP': tmp, 'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': 'NicoCipher/JobSift', 'GITHUB_REPOSITORY_ID': '1356268330', 'GITHUB_REPOSITORY_OWNER': 'NicoCipher', 'GITHUB_WORKFLOW': 'Review source search', 'GITHUB_WORKFLOW_REF': 'NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main', 'GITHUB_REF': 'refs/heads/main', 'GITHUB_SHA': run.head, 'GITHUB_WORKFLOW_SHA': run.head, 'GITHUB_RUN_ID': str(run.run_id), 'GITHUB_RUN_ATTEMPT': '1', 'JOBSIFT_INDEX_HCL_FIRST_RECIPIENT': crypto.recipient_public_key(recipient), 'JOBSIFT_INDEX_HCL_FIRST_MANAGED_BRIEF': base64.b64encode(json.dumps(payload).encode()).decode(), 'JOBSIFT_INDEX_HCL_FIRST_BRIEF_SHA': fingerprint, 'JOBSIFT_INDEX_HCL_FIRST_STABLE_SHA': _stable_brief_fingerprint(brief), 'JOBSIFT_INDEX_HCL_FIRST_PROFILE_SHA': hashlib.sha256(b'synthetic-profile').hexdigest(), 'JOBSIFT_INDEX_JOURNAL_AEAD_KEY': base64.b64encode(key).decode(), 'HEADCOUNTLABS_API_KEY': 'synthetic-key-only'}
            with patch.object(scope,'BASELINE_AT',hour):
                fields=scope.remote_continuity_fields(run)
            metadata = fields | {'key_updated_at':scope.KEY_UPDATE_MINUTE.isoformat(), 'metadata_checked_at':now.isoformat(), 'paid_off_checked_at':now.isoformat()}
            raw=json.dumps(metadata,sort_keys=True,separators=(',',':'),ensure_ascii=True)
            env.update(JOBSIFT_INDEX_HCL_FIRST_CONTINUITY=raw,JOBSIFT_INDEX_HCL_FIRST_CONTINUITY_SHA=hashlib.sha256(raw.encode()).hexdigest())
            with patch.object(scope,'BASELINE_AT',hour), patch.dict(os.environ, {}, clear=True), patch.object(socket.socket, 'connect', side_effect=AssertionError('no network')), patch('socket.getaddrinfo', side_effect=AssertionError('no DNS')), patch.object(httpx.HTTPTransport, 'handle_request', handler), patch.object(scope, 'FIRST_PIN', pin), patch.object(runner, 'verify_first_headcount_run', return_value=run), patch.object(runner, '_install_token', return_value='ghs_synthetic-only'), patch.object(runner, '_verify_rules'), patch.object(runner, '_api'), patch.object(runner, '_writer', return_value=fixture):
                self.assertTrue(runner._source(env))
                receipt = Path(tmp, 'jobsift-first-managed-delivery.enc').read_bytes()
                evidence = open_private_delivery_evidence(recipient, receipt, run_id=run.run_id, attempt=1, head_sha=run.head)
                self.assertEqual(evidence.client_id, brief.client_id)
                self.assertEqual(evidence.brief_sha256, _stable_brief_fingerprint(brief))
                self.assertEqual(evidence.job.source_job_id, '7000000000')
                before = list(calls)
                Path(tmp, 'jobsift-first-managed-delivery.enc').unlink()
                with self.assertRaises(IndexJournalHeld):
                    runner._source(env)
                self.assertEqual(calls, before)
        self.assertEqual(fixture.creations, 2)
        self.assertEqual([host for host, _ in calls], ['api.headcountlabs.com', 'api.smartrecruiters.com', 'jobs.smartrecruiters.com'])

    def test_closed_first_form_uses_remaining_distinct_candidate(self):
        now = datetime.now(UTC)
        hour = now.replace(minute=0, second=0, microsecond=0)
        key = os.urandom(32)
        with patch('test_shared_index_slot_checkpoint.NOW', now), patch('test_shared_index_slot_checkpoint._floor', return_value=ProviderFloor(now.date().isoformat(), now.strftime('%Y-%m'), 0, 0)):
            fixture = Fixture(key)
            fixture.record = IndexCheckpointRecord('a' * 40, INITIAL_README_HEAD, seal_counter_checkpoint(decode_counter_checkpoint(_seed()), key=key, repository_id=REPOSITORY_ID, ref=JOURNAL_REF, parent=INITIAL_README_HEAD))
        pin = fixture.pin()
        run = scope.VerifiedFirstHeadcountRun(12345, 'c' * 40, hour, now, pin)
        brief = SearchBrief.model_validate({'client_id': 'synthetic-first-managed-client', 'target_roles': ['Software Engineer'], 'target_market': {'countries': ['United States'], 'intent': 'must', 'unknown_policy': 'review'}, 'work_mode': {'modes': ['remote'], 'intent': 'must', 'unknown_policy': 'review'}, 'posting_freshness': {'max_age_hours': 72, 'unknown_policy': 'reject'}})
        payload = brief.model_dump(mode='json')
        fingerprint = provisioning_payload_sha256(payload)
        recipient = crypto.generate_recipient_key()
        calls = []
        url = 'https://jobs.smartrecruiters.com/Example0/7000000000-role'
        second_url = 'https://jobs.smartrecruiters.com/Example1/7000000001-role'

        def handler(_transport, request):
            calls.append((request.url.host, request.url.path))
            if request.url.host == 'api.headcountlabs.com':
                self.assertEqual(fixture.creations, 1)
                self.assertEqual(request.url.params['limit'], '50')
                self.assertNotIn('has_application_url', request.url.params)
                self.assertIn('fields', request.url.params)
                record = {'job_id': 'synthetic-0', 'employer_name': {'state': 'known', 'value': 'Example 0'}, 'title': {'state': 'known', 'value': 'Senior Software Engineer'}, 'work_arrangement': {'state': 'known', 'value': 'remote'}, 'locations': [{'state': 'known', 'value': {'country': 'US'}}], 'currentness': 'current', 'stale': False, 'postings': [{'source': 'smartrecruiters', 'posting_status': 'listed', 'posting_url': {'state': 'known', 'value': url}, 'application_url': {'state': 'known', 'value': url + '/apply'}}]}
                second = json.loads(json.dumps(record).replace('synthetic-0','synthetic-1').replace('Example 0','Example 1').replace(url,second_url))
                headers = {'X-Data-Requests-Window': 'day', 'X-Data-Requests-Used': '1', 'X-Data-Requests-Limit': '1000', 'X-Data-Requests-Remaining': '999', 'X-Data-Records-Used': '2', 'X-Data-Records-Limit': '100000', 'X-Data-Records-Remaining': '99998', 'X-Data-Records-Charged': '2', 'X-Data-Records-Reset': _month_reset(now).strftime('%Y-%m-%dT%H:%M:%SZ'), 'content-type': 'application/json'}
                data = json.dumps({'data': [record,second]}).encode()
                return httpx.Response(200, headers=headers, stream=httpx.ByteStream(data))
            self.assertEqual(fixture.creations, 2)
            if request.url.host == 'api.smartrecruiters.com':
                second = '7000000001' in request.url.path
                current_url=second_url if second else url
                employer='Example1' if second else 'Example0'
                posting='7000000001' if second else '7000000000'
                data = {'id': posting, 'name': 'Senior Software Engineer', 'active': True, 'releasedDate': (now - timedelta(hours=8)).isoformat(), 'postingUrl': current_url, 'applyUrl': current_url + '/apply', 'company': {'identifier': employer, 'name': employer}, 'location': {'country': 'us', 'remote': True, 'city': 'Remote'}, 'jobAd': {'sections': {'jobDescription': {'text': 'Remote software engineer role'}}}}
                return httpx.Response(200, json=data)
            if request.url.host == 'jobs.smartrecruiters.com':
                if '7000000000' in request.url.path:
                    return httpx.Response(410,headers={'content-type':'text/html'},text='Closed')
                return httpx.Response(200, headers={'content-type': 'text/html'}, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>')
            self.fail('Unexpected request fixture host')
        with tempfile.TemporaryDirectory() as tmp:
            env = {'RUNNER_TEMP': tmp, 'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': 'NicoCipher/JobSift', 'GITHUB_REPOSITORY_ID': '1356268330', 'GITHUB_REPOSITORY_OWNER': 'NicoCipher', 'GITHUB_WORKFLOW': 'Review source search', 'GITHUB_WORKFLOW_REF': 'NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main', 'GITHUB_REF': 'refs/heads/main', 'GITHUB_SHA': run.head, 'GITHUB_WORKFLOW_SHA': run.head, 'GITHUB_RUN_ID': str(run.run_id), 'GITHUB_RUN_ATTEMPT': '1', 'JOBSIFT_INDEX_HCL_FIRST_RECIPIENT': crypto.recipient_public_key(recipient), 'JOBSIFT_INDEX_HCL_FIRST_MANAGED_BRIEF': base64.b64encode(json.dumps(payload).encode()).decode(), 'JOBSIFT_INDEX_HCL_FIRST_BRIEF_SHA': fingerprint, 'JOBSIFT_INDEX_HCL_FIRST_STABLE_SHA': _stable_brief_fingerprint(brief), 'JOBSIFT_INDEX_HCL_FIRST_PROFILE_SHA': hashlib.sha256(b'synthetic-profile').hexdigest(), 'JOBSIFT_INDEX_JOURNAL_AEAD_KEY': base64.b64encode(key).decode(), 'HEADCOUNTLABS_API_KEY': 'synthetic-key-only'}
            with patch.object(scope,'BASELINE_AT',hour):
                fields=scope.remote_continuity_fields(run)
            metadata = fields | {'key_updated_at':scope.KEY_UPDATE_MINUTE.isoformat(), 'metadata_checked_at':now.isoformat(), 'paid_off_checked_at':now.isoformat()}
            raw=json.dumps(metadata,sort_keys=True,separators=(',',':'),ensure_ascii=True)
            env.update(JOBSIFT_INDEX_HCL_FIRST_CONTINUITY=raw,JOBSIFT_INDEX_HCL_FIRST_CONTINUITY_SHA=hashlib.sha256(raw.encode()).hexdigest())
            with patch.object(scope,'BASELINE_AT',hour), patch.dict(os.environ, {}, clear=True), patch.object(socket.socket, 'connect', side_effect=AssertionError('no network')), patch('socket.getaddrinfo', side_effect=AssertionError('no DNS')), patch.object(httpx.HTTPTransport, 'handle_request', handler), patch.object(scope, 'FIRST_PIN', pin), patch.object(runner, 'verify_first_headcount_run', return_value=run), patch.object(runner, '_install_token', return_value='ghs_synthetic-only'), patch.object(runner, '_verify_rules'), patch.object(runner, '_api'), patch.object(runner, '_writer', return_value=fixture):
                self.assertTrue(runner._source(env))
                receipt = Path(tmp, 'jobsift-first-managed-delivery.enc').read_bytes()
                evidence = open_private_delivery_evidence(recipient, receipt, run_id=run.run_id, attempt=1, head_sha=run.head)
                self.assertEqual(evidence.client_id, brief.client_id)
                self.assertEqual(evidence.brief_sha256, _stable_brief_fingerprint(brief))
                self.assertEqual(evidence.job.source_job_id, '7000000001')
                before = list(calls)
                Path(tmp, 'jobsift-first-managed-delivery.enc').unlink()
                with self.assertRaises(IndexJournalHeld):
                    runner._source(env)
                self.assertEqual(calls, before)
        self.assertEqual(fixture.creations, 2)
        self.assertEqual([host for host, _ in calls], ['api.headcountlabs.com', 'api.smartrecruiters.com','api.smartrecruiters.com', 'jobs.smartrecruiters.com','jobs.smartrecruiters.com'])
