"""Bounded provider control-plane read for a protected transfer issuer.

This does not open Postgres, alter quotas, infer other consumers, or issue a
transfer permit. The protected caller supplies an independently pinned project
and organization, expected provider cap, and already-authorized API credential.
No raw API response or credential is retained in the observation.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.headcount_hourly_session import _direct_client
from job_scout.neon_github_journal_transport import _bad_constant, _unique
from job_scout.neon_transfer_budget import TRANSFER_CEILING_BYTES, TRANSFER_LIMIT_BYTES

_API = 'https://console.neon.tech/api/v2/projects/'
_BODY_CAP = 64 * 1024
_DECEMBER_CAP = 4_700_000_000


class ProjectMeterHeld(RuntimeError):
    """Fixed reason, deliberately no provider payload or private identity."""


@dataclass(frozen=True)
class ProjectTransferObservation:
    org_id: str = field(repr=False)
    project_id: str = field(repr=False)
    period_start: datetime
    period_end: datetime
    captured_at: datetime
    metadata_updated_at: datetime
    provider_cap_bytes: int
    used_bytes: int

    @property
    def fresh_metadata(self):
        # updated_at represents project metadata; by itself it is not proof
        # that all billing telemetry/outstanding consumer charges are current.
        return timedelta(0) <= self.captured_at-self.metadata_updated_at <= timedelta(minutes=30)


def _hold():
    raise ProjectMeterHeld('Neon project meter held') from None


def _parse_time(value):
    if type(value) is not str:
        _hold()
    parsed=datetime.fromisoformat(value)
    if parsed.tzinfo is not UTC:
        _hold()
    return parsed


def parse_project_transfer_observation(payload, *, expected_org_id, expected_project_id,
                                       expected_provider_cap_bytes, captured_at):
    """Reject wrong scope, absent quota, wrong period and malformed counters."""
    try:
        if (type(payload) is not dict or type(payload.get('project')) is not dict
                or type(captured_at) is not datetime or captured_at.tzinfo is not UTC
                or type(expected_org_id) is not str or not expected_org_id
                or type(expected_project_id) is not str or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,127}',expected_project_id)):
            _hold()
        project=payload['project']
        if project.get('id')!=expected_project_id or project.get('org_id')!=expected_org_id:
            _hold()
        period_start=_parse_time(project.get('consumption_period_start'))
        period_end=_parse_time(project.get('consumption_period_end'))
        updated=_parse_time(project.get('updated_at'))
        month=captured_at.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
        next_month=month.replace(year=month.year+1,month=1) if month.month==12 else month.replace(month=month.month+1)
        # The only temporary provider cap currently approved is December 2026.
        # No other month or automatic transfer policy is relaxed by observing it.
        allowed_cap = _DECEMBER_CAP if (month.year,month.month)==(2026,12) else TRANSFER_CEILING_BYTES
        settings=project.get('settings')
        quotas=settings.get('quota') if type(settings) is dict else None
        cap=quotas.get('data_transfer_bytes') if type(quotas) is dict else None
        used=project.get('data_transfer_bytes')
        if ((period_start,period_end)!=(month,next_month) or not month<=updated<=captured_at<next_month
                or type(expected_provider_cap_bytes) is not int or expected_provider_cap_bytes not in (TRANSFER_CEILING_BYTES,allowed_cap)
                or type(cap) is not int or cap!=expected_provider_cap_bytes
                or type(used) is not int or not 0<=used<=TRANSFER_LIMIT_BYTES):
            _hold()
        return ProjectTransferObservation(expected_org_id,expected_project_id,month,next_month,captured_at,updated,cap,used)
    except Exception:  # noqa: BLE001 -- do not leak account/provider response.
        _hold()


def read_project_transfer_observation(client, *, api_key, expected_org_id, expected_project_id,
                                      expected_provider_cap_bytes, clock):
    """One exact documented GET from the already authorized protected caller.

    This control-plane read is not a database transfer and cannot itself
    authorize a shared reservation. Never retry an uncertain response, follow
    a returned URL, invoke a mutation, or read the key from a different scope.
    """
    try:
        if (type(api_key) is not str or not api_key.isascii() or not 1<=len(api_key)<=512
                or any(ch.isspace() for ch in api_key) or type(expected_project_id) is not str
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,127}',expected_project_id)
                or not _direct_client(client,client._transport)):
            _hold()
        started=clock()
        if type(started) is not datetime or started.tzinfo is not UTC:
            _hold()
        request=httpx.Request('GET',_API+expected_project_id,headers={
            'Authorization':'Bearer '+api_key,'Accept':'application/json','Accept-Encoding':'identity',
            'Cache-Control':'no-cache, no-store'},
            extensions={'timeout':{'connect':5.0,'read':5.0,'write':5.0,'pool':5.0}})
        response=client.send(request,stream=True,follow_redirects=False,auth=None)
        try:
            if response.status_code!=200 or response.headers.get_list('age') not in ([], ['0']) or response.headers.get('content-type','').split(';',1)[0].strip().casefold()!='application/json' \
                    or response.headers.get('content-encoding','identity').casefold()!='identity' or 'content-range' in response.headers:
                _hold()
            data=bytearray()
            for chunk in response.iter_raw(chunk_size=8192):
                if len(data)+len(chunk)>_BODY_CAP:
                    _hold()
                data.extend(chunk)
            payload=json.loads(data.decode('utf-8'),object_pairs_hook=_unique,parse_constant=_bad_constant)
        finally:
            response.close()
        captured=clock()
        if type(captured) is not datetime or captured.tzinfo is not UTC or not started<=captured<=started+timedelta(seconds=30):
            _hold()
        return parse_project_transfer_observation(payload,expected_org_id=expected_org_id,expected_project_id=expected_project_id,
            expected_provider_cap_bytes=expected_provider_cap_bytes,captured_at=captured)
    except Exception:  # noqa: BLE001 -- no secrets or private response in errors.
        _hold()


@dataclass(frozen=True)
class FreePlanObservation:
    """Actual organization plan reported by the provider, not a spend permit."""
    org_id: str = field(repr=False)
    captured_at: datetime


def read_free_plan_observation(client, *, api_key, expected_org_id, clock):
    """One read-only exact organization plan observation; never query Postgres."""
    try:
        if (type(api_key) is not str or not api_key.isascii() or not 1 <= len(api_key) <= 512
                or any(ch.isspace() for ch in api_key) or type(expected_org_id) is not str
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,127}', expected_org_id)
                or not _direct_client(client, client._transport)):
            _hold()
        started = clock()
        if type(started) is not datetime or started.tzinfo is not UTC:
            _hold()
        url = 'https://console.neon.tech/api/v2/users/me/organizations'
        request = httpx.Request('GET', url, headers={
            'Authorization': 'Bearer ' + api_key, 'Accept': 'application/json', 'Accept-Encoding': 'identity',
            'Cache-Control': 'no-cache, no-store',
        }, extensions={'timeout': {'connect': 5.0, 'read': 5.0, 'write': 5.0, 'pool': 5.0}})
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            if (response.request is not request or response.history or response.status_code != 200
                    or response.headers.get_list('age') not in ([], ['0'])
                    or response.headers.get_list('set-cookie') or response.headers.get_list('content-range')
                    or response.headers.get_list('content-encoding') not in ([], ['identity'])
                    or len(response.headers.get_list('content-type')) != 1
                    or response.headers['content-type'].split(';', 1)[0].strip().lower() != 'application/json'):
                _hold()
            lengths = response.headers.get_list('content-length')
            if len(lengths) > 1 or lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                                               or int(lengths[0]) > _BODY_CAP):
                _hold()
            body = bytearray()
            for chunk in response.iter_raw(chunk_size=8192):
                at = clock()
                if (type(at) is not datetime or at.tzinfo is not UTC or not started <= at <= started + timedelta(seconds=30)
                        or len(body) + len(chunk) > _BODY_CAP):
                    _hold()
                body.extend(chunk)
            if lengths and len(body) != int(lengths[0]):
                _hold()
            data = json.loads(body.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_bad_constant)
        finally:
            response.close()
        captured = clock()
        if (type(captured) is not datetime or captured.tzinfo is not UTC
                or not started <= captured <= started + timedelta(seconds=30)
                or type(data) is not dict or type(data.get('organizations')) is not list):
            _hold()
        # A plan string is deliberately never inferred from an allowance or a prefix.
        # Unknown legacy/paid/agent plan labels hold rather than guessing.
        matches = [entry for entry in data['organizations'] if type(entry) is dict and entry.get('id') == expected_org_id]
        if len(matches) != 1 or matches[0].get('plan') != 'free':
            _hold()
        return FreePlanObservation(expected_org_id, captured)
    except Exception:  # noqa: BLE001 -- no private organization data or credential in errors.
        _hold()
