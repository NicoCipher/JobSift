"""Real recurring accounting and one exact fictional analytics observation."""
import hashlib
import json
import os
import socket
import unittest
from datetime import timedelta
from unittest.mock import patch

import httpx
from test_shared_index_journal import NOW, JournalFixture

from job_scout.headcount_daily_bootstrap import DailyHeadcountBootstrapSession
from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
from job_scout.storage.shared_index_journal import IndexJournalHeld, IndexQuotaJournal


class DailyBootstrapTests(unittest.TestCase):
    def test_one_confirmed_analytics_and_unknown_hold(self):
        for mode in ('valid','unknown'):
            with self.subTest(mode=mode):
                key = os.urandom(32)
                fixture = JournalFixture(key)
                tomorrow = NOW + timedelta(days=1)
                charge = IndexQuotaJournal(fixture).continuity_bootstrap_charge(fixture.pin(),key=key,
                    now=tomorrow,standing_account_scope_verified=True)
                pin = fixture.pin()
                calls=[]
                def handler(_transport,request,calls=calls,fixture=fixture,tomorrow=tomorrow,mode=mode):
                    calls.append(request.url)
                    self.assertEqual(fixture.creations,1)
                    headers={'content-type':'application/json','X-Data-Requests-Window':'day',
                             'X-Data-Requests-Used':'1','X-Data-Requests-Limit':'1000','X-Data-Requests-Remaining':'999',
                             'X-Data-Records-Used':'0','X-Data-Records-Limit':'100000','X-Data-Records-Remaining':'100000',
                             'X-Data-Records-Reset':_month_reset(tomorrow).strftime('%Y-%m-%dT%H:%M:%SZ'),
                             'X-Data-Records-Charged':'invalid' if mode=='unknown' else '0'}
                    body=json.dumps({'query_timestamp':tomorrow.isoformat(),'time_basis':_TIME_BASIS,'group_by':None,'data':[]}).encode()
                    return httpx.Response(200,headers=headers,stream=httpx.ByteStream(body))
                def settle_confirmed(*,permit,actual_records,floor,fixture=fixture,pin=pin,key=key,tomorrow=tomorrow):
                    return IndexQuotaJournal(fixture).bootstrap_settle(pin,permit,key=key,actual_records=actual_records,
                        now=tomorrow,floor=floor)
                with patch.object(httpx.HTTPTransport,'handle_request',handler), \
                        patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
                        httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
                    session=DailyHeadcountBootstrapSession(charge=charge,
                        account_key_sha256=hashlib.sha256(b'synthetic-key').hexdigest(),original_hour=tomorrow,
                        verified_at=tomorrow,deadline=tomorrow+timedelta(minutes=5),standing_account_scope_verified=True,
                        client=client,clock=lambda tomorrow=tomorrow:tomorrow,settle_confirmed=settle_confirmed)
                    if mode=='valid':
                        self.assertEqual(session.observe_and_settle('synthetic-key').requests,1)
                        self.assertEqual(fixture.creations,2)
                    else:
                        with self.assertRaises(IndexJournalHeld):
                            session.observe_and_settle('synthetic-key')
                        self.assertEqual(fixture.creations,1)
                    with self.assertRaises(IndexJournalHeld):
                        session.observe_and_settle('synthetic-key')
                    self.assertEqual(len(calls),1)
