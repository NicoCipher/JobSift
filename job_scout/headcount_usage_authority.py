"""Isolated strict Headcount response validator; no live authority constructor.

Protected account/restore and transport observations must come from the future
trusted hosted adapter, never from provider body fields or an environment flag.
The current SharedIndexSession accepts synthetic injected evidence only.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from job_scout.headcount_usage_fields import (
    _MAX_NUMBER,
    ANALYTICS_BODY_CAP,
    DAILY_REQUEST_CAP,
    FREE_TIER_RECORD_ALLOWANCE,
    _analytics_records,
    _canonical_utc,
    _check_response_freshness,
    _header,
    _int,
    _month_reset,
    _triad,
    _uint,
    _unique_json,
    _utc,
)
from job_scout.shared_index_session import (
    TrustedRunEvidence,
    VerifiedUsageResponse,
    scheduled_scope_id,
)
from job_scout.storage.shared_index_quota import ProviderFloor, Reservation
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE


@dataclass(frozen=True)
class ProtectedAccountAttestation:
    """Trusted external assertion, not a way to establish trust by construction.

    The protected adapter must verify account-wide free cap, key ownership and
    all previous local/pending/other-source charges including backup restore.
    The key digest is in-memory binding only; it is not the account identity.
    """

    run: TrustedRunEvidence = field(repr=False)
    reconciled_at: datetime
    namespace: str
    account_wide_free_cap_verified: bool
    prior_and_pending_charges_reconciled: bool
    restore_and_other_sources_reconciled: bool


@dataclass(frozen=True)
class ResponseObservation:
    """Exact one-use controlled GET observation, injected by trusted transport.

    Existing production workflow cannot construct this proof. The actual test
    fixture uses MockTransport and explicit synthetic timestamps.
    """

    permit: Reservation = field(repr=False)
    request: httpx.Request = field(repr=False)
    response: httpx.Response = field(repr=False)
    sent_at: datetime
    received_at: datetime
    direct_authenticated_no_retry: bool


def validate_headcount_usage(
    response: httpx.Response, permit: Reservation, *,
    account: ProtectedAccountAttestation, observation: ResponseObservation,
) -> VerifiedUsageResponse | None:
    """Return exact observed floor/debit or hold. No network or persistent writes.

    Positive control-endpoint debit is returned as an observed overrun so the
    existing guarded session halts rather than discarding known accounting.
    This method assumes its protected attestation and transport observation
    came from trusted components. There is no live adapter in this tranche.
    """
    try:
        if type(account) is not ProtectedAccountAttestation or type(observation) is not ResponseObservation or type(permit) is not Reservation:
            return None
        if (account.namespace != SHARED_INDEX_QUOTA_SOURCE or type(account.run) is not TrustedRunEvidence
                or account.account_wide_free_cap_verified is not True or account.prior_and_pending_charges_reconciled is not True
                or account.restore_and_other_sources_reconciled is not True or observation.direct_authenticated_no_retry is not True
                or observation.permit != permit or observation.response is not response or permit.source != "headcountlabs"
                or permit.scope != account.run.scope or response.status_code != 200 or response.history
                or observation.request is not response.request or response.request.method != "GET"):
            return None
        sent, received, reconciled = map(_utc, (observation.sent_at, observation.received_at, account.reconciled_at))
        slot = _utc(account.run.original_slot)
        if (not slot <= reconciled <= sent <= received or received >= slot + timedelta(minutes=30)
                or sent.date() != received.date() or sent.date() != slot.date()
                or permit.scope.run_id != scheduled_scope_id(slot)
                or slot.hour not in {0, 8, 16} or slot.minute != 43 or slot.second or slot.microsecond):
            return None
        request = observation.request
        url = request.url
        if (url.scheme != "https" or url.host != "api.headcountlabs.com" or url.port is not None or url.userinfo
                or url.fragment or url.path not in {"/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"}):
            return None
        query = request.url.params.multi_items()
        if len({key for key, _ in query}) != len(query):
            return None
        authorization = request.headers.get_list("Authorization")
        fingerprint = account.run.account_key_sha256
        if (not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or len(authorization) != 1 or not authorization[0].startswith("Bearer ") or "," in authorization[0]
                or not authorization[0][7:] or any(ch.isspace() for ch in authorization[0][7:])
                or not hmac.compare_digest(hashlib.sha256(authorization[0][7:].encode()).hexdigest(), fingerprint)):
            return None
        _check_response_freshness(response, sent, received)
        if _header(response, "X-Data-Requests-Window") != "day":
            return None
        requests = _triad(response, "X-Data-Requests", DAILY_REQUEST_CAP)
        records = _triad(response, "X-Data-Records", FREE_TIER_RECORD_ALLOWANCE)
        if _canonical_utc(_header(response, "X-Data-Records-Reset")) != _month_reset(sent):
            return None
        # Bounded parsing, not a transport byte guarantee. The future trusted
        # direct adapter must enforce the body cap during receive as well.
        max_body = ANALYTICS_BODY_CAP if url.path == "/v1/usage/analytics" else 4 * 1024 if url.path == "/v1/jobs/count" else 2 * 1024 * 1024
        if len(response.content) > max_body:
            return None
        body = _unique_json(response)
        if not isinstance(body, dict):
            return None
        raw_charge = _header(response, "X-Data-Records-Charged", optional=url.path != "/v1/jobs")
        charged = 0 if raw_charge is None else _uint(raw_charge)
        if url.path == "/v1/usage/analytics":
            if permit.max_records != 0 or permit.ordinal != 0:
                return None
            records = max(records, _analytics_records(body, request, sent, received, requests))
        elif url.path == "/v1/jobs/count":
            if permit.ordinal == 0 or permit.max_records != 0 or permit.bootstrap or not _int(body.get("count")):
                return None
        else:
            limits = url.params.get_list("limit")
            if (permit.ordinal == 0 or permit.bootstrap or permit.max_records <= 0 or len(limits) != 1 or _uint(limits[0]) != permit.max_records
                    or not isinstance(body.get("data"), list) or any(not isinstance(row, dict) for row in body["data"])):
                return None
            charged = max(charged, len(body["data"]))
        if charged > records or records > _MAX_NUMBER:
            return None
        return VerifiedUsageResponse(ProviderFloor(sent.date().isoformat(), sent.strftime("%Y-%m"), records, requests), charged)
    except (TypeError, ValueError, RuntimeError, OverflowError, RecursionError):
        return None
