"""Prepared launcher never uses an unpinned target or retries an uncertain dial."""
import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from job_scout import neon_provider_pilot_launcher as launcher
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, ProviderPilotScope

NOW = datetime(2026,12,27,21,0,tzinfo=UTC)
IP = '8.8.8.8'  # Test socket only; no connection to this address is made.
SCOPE = ProviderPilotScope('fixture-org','withered-sound-28731894','123','a'*40,'b'*64,'c'*64,'d'*64,'e'*64,
    NOW,NOW+timedelta(minutes=5),5_000_000,'f'*64,hashlib.sha256(IP.encode()).hexdigest(),hashlib.sha256(b'worker@fixture.iam.gserviceaccount.com').hexdigest())


def test_empty_environment_holds_before_network_or_driver():
    with patch('socket.socket',side_effect=AssertionError('network forbidden')), pytest.raises(ProviderPilotHeld):
        launcher.run_protected_pilot({})


def test_canonical_scope_record_rejects_wrong_fields_and_time():
    raw = asdict(SCOPE)
    for field in ('approved_at','deadline'):
        raw[field] = raw[field].isoformat()
    encode = lambda value: json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True)
    assert launcher._record(encode(raw),ProviderPilotScope,('approved_at','deadline')) == SCOPE
    with pytest.raises(ProviderPilotHeld):
        launcher._record(encode(raw | {'unexpected':'field'}),ProviderPilotScope,('approved_at','deadline'))
    with pytest.raises(ProviderPilotHeld):
        launcher._record(encode(raw | {'approved_at':'2026-12-27T21:00:00'}),ProviderPilotScope,('approved_at','deadline'))


def test_pinned_public_literal_dial_is_one_use_no_dns():
    calls=[]
    fake = SimpleNamespace(settimeout=lambda value:calls.append(('timeout',value)),
                           connect=lambda value:calls.append(('connect',value)),close=lambda:None)
    with patch('socket.socket',return_value=fake), patch('socket.getaddrinfo',side_effect=AssertionError('DNS forbidden')):
        dial = launcher._literal_dial(SCOPE,'fixture.neon.tech',IP)
        assert dial(RelayTarget('fixture.neon.tech',5432),2.0) is fake
        with pytest.raises(ProviderPilotHeld):
            dial(RelayTarget('fixture.neon.tech',5432),2.0)
        with pytest.raises(ProviderPilotHeld):
            launcher._literal_dial(SCOPE,'fixture.neon.tech','127.0.0.1')
        assert calls == [('timeout',2.0),('connect',(IP,5432))]



def test_only_exact_google_service_account_no_external_credential_endpoint():
    data = {'type':'service_account','project_id':'fixture','private_key_id':'fixture-key','private_key':'synthetic-only',
            'client_id':'123','client_email':'worker@fixture.iam.gserviceaccount.com',
            'token_uri':'https://oauth2.googleapis.com/token'}
    assert launcher._validate_google_service_account(json.dumps(data),SCOPE) == data
    for changes in ({'type':'external_account'},{'token_uri':'https://example.invalid/token'},
                    {'universe_domain':'example.invalid'},{'client_email':'other@fixture.iam.gserviceaccount.com'},
                    {'service_account_impersonation_url':'https://example.invalid'}):
        with pytest.raises(ProviderPilotHeld):
            launcher._validate_google_service_account(json.dumps(data | changes),SCOPE)
