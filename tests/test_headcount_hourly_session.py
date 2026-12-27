"""Existing GET gate with disposable synthetic transport and journal receipts."""
import json
import os
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from test_headcount_hourly_list_receipt import EVIDENCE, FLOOR, KEY, SENT, headers

from job_scout.headcount_hourly_session import MAX_BODY, JournalBoundHeadcountListSession
from job_scout.headcountlabs import HeadcountLabsDiscovery, HeadcountLabsStopError
from job_scout.storage.shared_index_journal import ConfirmedQuotaSettlement
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


class ExistingGate(unittest.TestCase):

    def run_case(self, scenario):
        calls = []
        settlements = []

        def handler(request):
            calls.append(request.url)
            h = headers(None if scenario == 'unknown' else '2')
            h['content-type'] = 'application/json'
            if scenario == 'oversize':
                h['content-length'] = str(MAX_BODY + 1)
                data = b'{}'
            else:
                data = json.dumps({'data': [{}, {}]}).encode()
                h['content-length'] = str(len(data))
            return httpx.Response(200, headers=h, stream=httpx.ByteStream(data))

        def finalize(**kwargs):
            settlements.append(kwargs)
            return ConfirmedQuotaSettlement('e' * 40, 1, 0)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch.object(socket.socket, 'connect', side_effect=AssertionError('network denied')), patch('socket.getaddrinfo', side_effect=AssertionError('DNS denied')), httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
            store = SourceDiscoveryStore(SQLiteRepository(Path(tmp) / 'local.db'))
            session = JournalBoundHeadcountListSession(evidence=EVIDENCE, store=store, client=client, clock=lambda: SENT, settle_confirmed=finalize)
            with patch('job_scout.headcount_hourly_session._direct_client', return_value=True):
                runner = HeadcountLabsDiscovery(client, store, api_key=KEY, enabled=True, max_records_per_run=10, max_requests_per_run=1, delay_seconds=0, clock=lambda: SENT, shared_index_session=session)
                params = {'limit': 10, 'country': 'CA' if scenario == 'wrong' else 'US'}

                def request():
                    return runner._request_json('/v1/jobs', params=params, now=SENT, expect_records=True, known_used=FLOOR.records)
                if scenario == 'good':
                    body, used = request()
                    self.assertEqual(len(body['data']), 2)
                    self.assertEqual(used, 269)
                    self.assertEqual(len(settlements), 1)
                    self.assertEqual(settlements[0]['actual_records'], 2)
                else:
                    with self.assertRaises(HeadcountLabsStopError):
                        request()
                    self.assertEqual(settlements, [])
                before = len(calls)
                with self.assertRaises(HeadcountLabsStopError):
                    request()
                self.assertEqual(len(calls), before)
                self.assertEqual(before, 0 if scenario == 'wrong' else 1)

    def test_limit_credential_clock_and_concurrent_claim_before_send(self):
        from datetime import timedelta
        from threading import Event, Thread

        from test_headcount_hourly_list_receipt import HOUR
        calls = []

        def handler(request):
            calls.append(request.url)
            h = headers('2')
            h['content-type'] = 'application/json'
            data = b'{"data":[{},{}]}'
            h['content-length'] = str(len(data))
            return httpx.Response(200, headers=h, stream=httpx.ByteStream(data))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch.object(socket.socket, 'connect', side_effect=AssertionError('network denied')), httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client, patch('job_scout.headcount_hourly_session._direct_client', return_value=True):
            store = SourceDiscoveryStore(SQLiteRepository(Path(tmp) / 'local.db'))

            def make(ev=EVIDENCE):
                return JournalBoundHeadcountListSession(evidence=ev, store=store, client=client, clock=lambda: SENT, settle_confirmed=lambda **_: ConfirmedQuotaSettlement('e' * 40, 1, 0))
            bad = make(replace(EVIDENCE, exact_url=httpx.URL('https://api.headcountlabs.com/v1/jobs?limit=100&country=US')))
            self.assertFalse(bad.validates(KEY, store, 10, 1, client))
            self.assertEqual(calls, [])

            def reserved():
                session = make()
                self.assertTrue(session.validates(KEY, store, 10, 1, client))
                permit = session.reserve('/v1/jobs', {'limit': 10, 'country': 'US'})
                self.assertIsNotNone(permit)
                return (session, permit)

            def send(session, permit, key=KEY):
                return session.send_observation(client=client, url='https://api.headcountlabs.com/v1/jobs', params={'limit': 10, 'country': 'US'}, headers={'Authorization': 'Bearer ' + key}, permit=permit)
            session, permit = reserved()
            with self.assertRaises(httpx.RequestError):
                send(session, permit, 'wrong')
            self.assertEqual(calls, [])
            session, permit = reserved()
            ticks = iter((SENT, HOUR + timedelta(hours=1)))
            session.clock = lambda: next(ticks)
            with self.assertRaises(httpx.RequestError):
                send(session, permit)
            self.assertEqual(calls, [])
            session, permit = reserved()
            entered = Event()
            release = Event()
            clock_calls = []
            results = []

            def clock():
                clock_calls.append(1)
                if len(clock_calls) == 1:
                    entered.set()
                    self.assertTrue(release.wait(3))
                return SENT
            session.clock = clock

            def first():
                try:
                    results.append(send(session, permit).status_code)
                except Exception as exc:  # noqa: BLE001 -- propagate thread failure to the assertion.
                    results.append(type(exc).__name__)
            thread = Thread(target=first)
            thread.start()
            self.assertTrue(entered.wait(3))
            with self.assertRaises(httpx.RequestError):
                send(session, permit)
            release.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(results, [200])
            self.assertEqual(len(calls), 1)

    def test_confirmed_one_request_and_exact_settlement(self):
        self.run_case('good')

    def test_wrong_scope_and_unknown_response_hold(self):
        for scenario in ('wrong', 'unknown', 'oversize'):
            with self.subTest(scenario=scenario):
                self.run_case(scenario)
