"""No-network checks for the first Headcount-only hourly list observation."""
import hashlib
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from job_scout.headcount_hourly_list_receipt import (
    HeadcountHourlyListEvidence,
    validate_hourly_list_receipt,
)
from job_scout.headcount_usage_authority import ResponseObservation
from job_scout.storage.shared_index_journal import ConfirmedQuotaCharge
from job_scout.storage.shared_index_quota import ProviderFloor, Reservation, RunScope
from job_scout.storage.shared_index_slot_checkpoint import (
    PlannedQuotaAttempt,
    SlotQuotaPlan,
    _scope,
)

HOUR = datetime(2026, 12, 27, 12, tzinfo=UTC)
SENT = HOUR + timedelta(minutes=30)
KEY = 'synthetic-key-only'
URL = httpx.URL('https://api.headcountlabs.com/v1/jobs', params={'limit': '10', 'country': 'US'})
FLOOR = ProviderFloor('2026-12-27', '2026-12', 267, 9)
PLAN = SlotQuotaPlan(HOUR, (PlannedQuotaAttempt('headcountlabs', 10),))
PERMIT = Reservation(_scope(PLAN, SENT), 0, 'headcountlabs', 10, str(uuid4()), False)
EVIDENCE = HeadcountHourlyListEvidence(PLAN, ConfirmedQuotaCharge('a' * 40, (PERMIT,), None), URL, hashlib.sha256(KEY.encode()).hexdigest(), FLOOR, SENT, True, True, True)

def headers(charged='2'):
    result = {'X-Data-Requests-Window': 'day', 'X-Data-Requests-Used': '10', 'X-Data-Requests-Limit': '1000', 'X-Data-Requests-Remaining': '990', 'X-Data-Records-Used': '269', 'X-Data-Records-Limit': '100000', 'X-Data-Records-Remaining': '99731', 'X-Data-Records-Reset': '2027-01-01T00:00:00Z'}
    if charged is not None:
        result['X-Data-Records-Charged'] = charged
    return result

def make(*, body=None, hdr=None, url=URL, key=KEY, permit=PERMIT, received=None):
    req = httpx.Request('GET', url, headers={'Authorization': 'Bearer ' + key})
    resp = httpx.Response(200, request=req, headers=headers() if hdr is None else hdr, json=body if body is not None else {'data': [{}, {}]})
    return (resp, permit, ResponseObservation(permit, req, resp, SENT, received or SENT + timedelta(seconds=1), True))

def check(parts, evidence=EVIDENCE):
    response, permit, observation = parts
    return validate_hourly_list_receipt(response, permit, evidence=evidence, observation=observation)

class HourlyListReceiptTests(unittest.TestCase):

    def test_ordinal_zero_positive_empty_and_overrun(self):
        result = check(make())
        self.assertEqual((result.actual_records, result.floor.records, result.floor.requests), (2, 269, 10))
        zero = check(make(body={'data': []}, hdr=headers('0')))
        self.assertEqual(zero.actual_records, 0)
        overrun = check(make(body={'data': [{}] * 11}, hdr=headers('10')))
        self.assertEqual(overrun.actual_records, 11)
        self.assertIsNone(check(make(body={'data': []}, hdr=headers(None))))

    def test_required_exact_authority_and_request(self):
        for modified in (replace(EVIDENCE, other_indexes_held=False), replace(EVIDENCE, paid_usage_off_verified=False), replace(EVIDENCE, headcount_continuity_verified=False), replace(EVIDENCE, confirmed_charge=replace(EVIDENCE.confirmed_charge, reservations=())), replace(EVIDENCE, floor=ProviderFloor(FLOOR.day, FLOOR.month, 270, 9))):
            with self.subTest(modified=modified):
                self.assertIsNone(check(make(), modified))
        self.assertIsNone(check(make(url=httpx.URL('https://api.headcountlabs.com/v1/jobs?limit=10&country=CA'))))
        self.assertIsNone(check(make(key='other-key')))
        self.assertIsNone(check(make(received=HOUR + timedelta(hours=1))))
        wrong = replace(PERMIT, scope=RunScope('2026-12-27:' + str(uuid4()), 10, 1))
        self.assertIsNone(check(make(permit=wrong)))

    def test_wrong_type_equal_objects_hold(self):

        class Equal:

            def __eq__(self, other):
                return True
        spoof = Equal()
        self.assertIsNone(check(make(), replace(EVIDENCE, confirmed_charge=replace(EVIDENCE.confirmed_charge, reservations=(spoof,)))))
        response, permit, obs = make()
        self.assertIsNone(check((response, permit, replace(obs, permit=spoof))))
        wrong = replace(PERMIT, scope=spoof)
        self.assertIsNone(check(make(permit=wrong)))

    def test_malformed_quota_proofs_hold(self):
        for name, value in [('X-Data-Records-Charged', '-1'), ('X-Data-Records-Reset', '2027-01-02T00:00:00Z'), ('X-Data-Requests-Remaining', '989'), ('X-Data-Records-Used', '0269')]:
            hdr = headers()
            hdr[name] = value
            self.assertIsNone(check(make(hdr=hdr)))
        self.assertIsNone(check(make(hdr=list(headers().items()) + [('X-Data-Records-Charged', '2')])))
        response, permit, obs = make()
        self.assertIsNone(check((response, permit, replace(obs, direct_authenticated_no_retry=False))))
