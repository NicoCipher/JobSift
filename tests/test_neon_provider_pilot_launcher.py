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


def test_native_counted_driver_requires_exact_active_pilot_loopback(monkeypatch, tmp_path):
    import os
    import threading

    from job_scout.neon_counted_connector import CountedDatabaseBinding
    from job_scout.neon_counted_relay import loopback_tls_parameters
    from job_scout.neon_provider_backed_pilot import _ProviderPilotTransport
    from job_scout.storage import postgres_connect as seam
    from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession

    for name in tuple(os.environ):
        if name.startswith("PG"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    calls = []
    sentinel = object()
    monkeypatch.setattr(seam, "_native_connect", lambda **params: calls.append(params) or sentinel)
    ca = tmp_path / "fixture-ca.pem"
    ca.write_text("fixture only")
    binding = CountedDatabaseBinding(RelayTarget("fixture.neon.tech", 5432), "fixture", "fixture",
                                     "postgresql://fixture:fake@fixture.neon.tech/fixture", str(ca))
    transport = object.__new__(_ProviderPilotTransport)
    transport._active = transport._opened = transport._bound = True
    transport._closed = transport._failed = False
    transport._lock = threading.Lock()
    transport._listener = SimpleNamespace(getsockname=lambda: ("127.0.0.1", 12345))
    transport._thread = object()
    transport._binding = binding
    transport._remaining = lambda: 10
    row_factory = lambda *_: None
    session = SequentialCountedRepositorySession(
        controlled_connector=transport, database_url=binding.database_url, row_factory=row_factory,
        clock=lambda: NOW, deadline=NOW + timedelta(minutes=1), max_leases=2,
    )
    params = binding.driver_parameters()
    params.update(loopback_tls_parameters(binding.target, local_port=12345, ca_file=str(ca)))
    params.update(row_factory=row_factory, autocommit=False, connect_timeout=5,
                  sslcertmode="disable", passfile=os.devnull, sslnegotiation="postgres")
    with pytest.raises(seam.NeonTransferAdmissionHeld):
        seam.connect_counted_provider_relay(**params)
    with seam.guarded_postgres_scope(lambda **_: sentinel), pytest.raises(seam.NeonTransferAdmissionHeld):
        seam.connect_counted_provider_relay(**params)
    with session:
        # Synthetic state at the precise in-flight first physical connection.
        session._leases = 1
        with transport._lock:
            for changed in ({"hostaddr": "198.51.100.1"}, {"port": 5432}, {"sslmode": "require"},
                            {"host": "other.neon.tech"}, {"password": "other"}, {"connect_timeout": 6},
                            {"dbname": "other"}):
                with pytest.raises(seam.NeonTransferAdmissionHeld):
                    seam.connect_counted_provider_relay(**(params | changed))
            monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "false")
            with pytest.raises(seam.NeonTransferAdmissionHeld):
                seam.connect_counted_provider_relay(**params)
            monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
            assert not calls
            with pytest.raises(seam.NeonTransferAdmissionHeld):
                seam.connect_counted_preparation_relay(**params)
            with pytest.raises(seam.NeonTransferAdmissionHeld):
                seam.connect_counted_resume_relay(**params)
            assert not calls
            assert seam.connect_counted_provider_relay(**params) is sentinel
            with pytest.raises(seam.NeonTransferAdmissionHeld):
                seam.connect_counted_provider_relay(**params)
    assert calls == [params]
