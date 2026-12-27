"""One exact metadata-only GET, no provider/database connection."""
import json
import socket
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx

from job_scout.neon_project_meter import (
    ProjectMeterHeld,
    parse_project_transfer_observation,
    read_project_transfer_observation,
)

NOW = datetime(2026,12,27,14,50,tzinfo=UTC)
PROJECT = 'fixture-project'
ORG = 'fixture-org'


def payload(at=NOW):
    return {'project':{'id':PROJECT,'org_id':ORG,'data_transfer_bytes':4_500_000_000,
        'consumption_period_start':'2026-12-01T00:00:00Z','consumption_period_end':'2027-01-01T00:00:00Z',
        'updated_at':at.isoformat(),'settings':{'quota':{'data_transfer_bytes':4_700_000_000}}}}


class ProjectMeterTests(unittest.TestCase):
    def test_one_exact_read_no_mutation_or_raw_credential_output(self):
        calls=[]
        def respond(_transport,request):
            calls.append((request.method,str(request.url)))
            self.assertEqual(request.headers['Authorization'],'Bearer synthetic')
            return httpx.Response(200,headers={'content-type':'application/json'},stream=httpx.ByteStream(json.dumps(payload()).encode()))
        with patch.object(httpx.HTTPTransport,'handle_request',respond), \
             patch.object(socket.socket,'connect',side_effect=AssertionError('network forbidden')), \
             httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
            result=read_project_transfer_observation(client,api_key='synthetic',expected_org_id=ORG,
                expected_project_id=PROJECT,expected_provider_cap_bytes=4_700_000_000,clock=lambda:NOW)
        self.assertEqual(calls,[('GET','https://console.neon.tech/api/v2/projects/fixture-project')])
        self.assertEqual(result.used_bytes,4_500_000_000)
        self.assertTrue(result.fresh_metadata)
        self.assertNotIn(PROJECT,repr(result))
        self.assertFalse(hasattr(result,'admission_authority'))

    def test_scope_freshness_and_cap_remain_separate(self):
        def parse(body,cap=4_700_000_000,org=ORG):
            return parse_project_transfer_observation(body,expected_org_id=org,expected_project_id=PROJECT,
                expected_provider_cap_bytes=cap,captured_at=NOW)
        self.assertFalse(parse(payload(NOW-timedelta(minutes=31))).fresh_metadata)
        with self.assertRaises(ProjectMeterHeld): parse(payload(),cap=4_000_000_000)
        with self.assertRaises(ProjectMeterHeld): parse(payload(),org='other')
        bad=payload();bad['project']['data_transfer_bytes']=True
        with self.assertRaises(ProjectMeterHeld): parse(bad)
