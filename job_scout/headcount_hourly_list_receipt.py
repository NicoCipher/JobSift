"""Strict accounting for one journal-backed Headcount-only hourly list.

No transport or authority issuer lives here. The caller must independently
establish the protected checkpoint, exact fixed request and account continuity.
This validates a returned observation; it never authorizes a new request.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.headcount_usage_authority import ResponseObservation
from job_scout.headcount_usage_fields import (
    DAILY_REQUEST_CAP,
    FREE_TIER_RECORD_ALLOWANCE,
    _canonical_utc,
    _check_response_freshness,
    _header,
    _month_reset,
    _triad,
    _uint,
    _unique_json,
)
from job_scout.shared_index_session import VerifiedUsageResponse
from job_scout.storage.shared_index_journal import ConfirmedQuotaCharge, _sha
from job_scout.storage.shared_index_quota import ProviderFloor, Reservation, RunScope, _uuid4
from job_scout.storage.shared_index_slot_checkpoint import SlotQuotaPlan, _scope
from job_scout.storage.shared_index_v3_slot_checkpoint import V3SlotAdmission, _authorize
from job_scout.storage.shared_quota_v2_preview import ProposedSource


@dataclass(frozen=True)
class HeadcountHourlyListEvidence:
    """Trusted caller's exact staged Headcount-only accounting evidence.

    Other indexes must remain held; this is not a claim their historical
    charges are reconciled. The caller proves the checkpoint and the actual
    contract of the bound account, not merely constructs these fields.
    """

    plan: SlotQuotaPlan
    confirmed_charge: ConfirmedQuotaCharge = field(repr=False)
    exact_url: httpx.URL = field(repr=False)
    account_key_sha256: str = field(repr=False)
    floor: ProviderFloor
    verified_at: datetime
    headcount_continuity_verified: bool
    other_indexes_held: bool
    paid_usage_off_verified: bool


@dataclass(frozen=True,kw_only=True)
class HeadcountStandingFreeOnlyListEvidence(HeadcountHourlyListEvidence):
    """Distinct cost protection, not a fresh paid-off claim or source grant."""
    free_only_cost_policy: object = field(repr=False)



@dataclass(frozen=True, repr=False)
class HeadcountCombinedV3ListEvidence:
    """An exact precharged member of an independently authorized V3 plan."""

    plan: SlotQuotaPlan
    admission: V3SlotAdmission
    confirmed_charge: ConfirmedQuotaCharge
    permit: Reservation
    exact_url: httpx.URL
    source_grant_sha256: str
    request_sha256: str
    account_key_sha256: str
    floor: ProviderFloor
    verified_at: datetime
    headcount_continuity_verified: bool
    paid_usage_off_verified: bool


def _combined_member(evidence, at):
    """Validate the complete charge, then select the sole exact HCL permit."""
    if type(evidence) is not HeadcountCombinedV3ListEvidence:
        return None
    try:
        plan, admission, charge, permit = evidence.plan, evidence.admission, evidence.confirmed_charge, evidence.permit
        _authorize(plan, admission, at)
        scope = _scope(plan, at, allow_yub=True)
        floor = evidence.floor
        if (type(floor) is not ProviderFloor or floor.day != at.date().isoformat()
                or floor.month != at.strftime('%Y-%m') or type(floor.records) is not int
                or type(floor.requests) is not int or not 0 <= floor.records <= FREE_TIER_RECORD_ALLOWANCE
                or not 0 <= floor.requests < DAILY_REQUEST_CAP):
            return None
        if (evidence.headcount_continuity_verified is not True or evidence.paid_usage_off_verified is not True
                or type(evidence.verified_at) is not datetime or evidence.verified_at.tzinfo is not UTC
                or not admission.verified_at <= evidence.verified_at <= at < admission.expires_at
                or len(plan.attempts) < 2 or type(charge) is not ConfirmedQuotaCharge
                or not _sha(charge.checkpoint_head,40) or charge.denial is not None
                or charge.admission_authority is not False or type(charge.reservations) is not tuple
                or len(charge.reservations) != len(plan.attempts)
                or any(type(p) is not Reservation or type(p.ordinal) is not int or p.ordinal != i
                       or p.source != plan.attempts[i].source or p.max_records != plan.attempts[i].maximum_records
                       or type(p.scope) is not RunScope or p.scope != scope or p.bootstrap is not False
                       or not _uuid4(p.token) for i,p in enumerate(charge.reservations))
                or len({p.token for p in charge.reservations}) != len(charge.reservations)
                or type(permit) is not Reservation or permit.source != 'headcountlabs'
                or type(permit.ordinal) is not int or not 0 <= permit.ordinal < len(plan.attempts)
                or charge.reservations[permit.ordinal] != permit
                or sum(p.source == 'headcountlabs' for p in charge.reservations) != 1
                or type(permit.max_records) is not int or not 0 < permit.max_records <= 60
                or not _sha(evidence.source_grant_sha256,64)
                or (ProposedSource.HEADCOUNT, evidence.source_grant_sha256) not in admission.source_grants
                or type(evidence.exact_url) is not httpx.URL
                or not _sha(evidence.request_sha256,64)
                or hashlib.sha256(str(evidence.exact_url).encode()).hexdigest() != evidence.request_sha256):
            return None
        return permit
    except (TypeError, ValueError, RuntimeError, AttributeError, OverflowError, RecursionError):
        return None


def _cost_evidence_valid(evidence, at):
    if type(evidence) is HeadcountCombinedV3ListEvidence:
        return _combined_member(evidence,at) is not None
    if type(evidence) is HeadcountHourlyListEvidence:
        return evidence.paid_usage_off_verified is True
    if type(evidence) is not HeadcountStandingFreeOnlyListEvidence:
        return False
    from job_scout.headcount_standing_free_only_policy import VerifiedStandingFreeOnlyPolicy
    from job_scout.headcountlabs import MONTHLY_RECORD_CAP

    cost=evidence.free_only_cost_policy
    return (evidence.paid_usage_off_verified is False and type(cost) is VerifiedStandingFreeOnlyPolicy
            and _sha(cost.policy_sha256,64) and _sha(cost.current_checkpoint_head,40)
            and type(at) is datetime and at.tzinfo is UTC and type(cost.expires_at) is datetime
            and cost.expires_at.tzinfo is UTC and at<cost.expires_at
            and cost.monthly_record_ceiling==MONTHLY_RECORD_CAP
            and type(cost.planned_records) is int and len(evidence.plan.attempts)==1
            and cost.planned_records==evidence.plan.attempts[0].maximum_records
            and cost.current_checkpoint_head!=evidence.confirmed_charge.checkpoint_head)


def validate_hourly_list_receipt(
    response: httpx.Response, permit: Reservation, *,
    evidence: HeadcountHourlyListEvidence, observation: ResponseObservation,
) -> VerifiedUsageResponse | None:
    try:
        if (type(evidence) not in (HeadcountHourlyListEvidence,HeadcountStandingFreeOnlyListEvidence,HeadcountCombinedV3ListEvidence) or type(observation) is not ResponseObservation
                or type(permit) is not Reservation or type(response) is not httpx.Response
                or evidence.headcount_continuity_verified is not True
                or (type(evidence) is not HeadcountCombinedV3ListEvidence and evidence.other_indexes_held is not True)
                or observation.direct_authenticated_no_retry is not True
                or type(observation.permit) is not Reservation or observation.permit != permit or observation.response is not response
                or observation.request is not response.request or response.request.method != "GET"
                or response.status_code != 200 or response.history):
            return None
        hour = evidence.plan.original_hour
        sent, received, verified = observation.sent_at, observation.received_at, evidence.verified_at
        if (any(type(at) is not datetime or at.tzinfo is not UTC for at in (hour, sent, received, verified))
                or not hour <= verified <= sent <= received < hour + timedelta(hours=1)
                or any(at.date() != hour.date() for at in (sent, received, verified))
                or not _cost_evidence_valid(evidence,sent) or not _cost_evidence_valid(evidence,received)):

            return None
        if type(evidence) is HeadcountCombinedV3ListEvidence:
            if _combined_member(evidence,sent) != permit or _combined_member(evidence,received) != permit:
                return None
        else:
            scope = _scope(evidence.plan, sent)
            # Initial rollout: only one fixed positive-list attempt, no count,
            # adaptive continuation, second index or new bootstrap.
            if (len(evidence.plan.attempts) != 1 or type(permit.ordinal) is not int or permit.ordinal != 0
                    or type(permit.scope) is not RunScope or permit.scope != scope or permit.source != "headcountlabs" or permit.bootstrap is not False
                    or not _uuid4(permit.token) or evidence.plan.attempts[0].source != permit.source
                    or type(permit.max_records) is not int or permit.max_records != evidence.plan.attempts[0].maximum_records):
                return None
            charge = evidence.confirmed_charge
            if (type(charge) is not ConfirmedQuotaCharge or not _sha(charge.checkpoint_head, 40)
                    or charge.denial is not None or charge.admission_authority is not False
                    or type(charge.reservations) is not tuple or len(charge.reservations) != 1
                    or type(charge.reservations[0]) is not Reservation or charge.reservations != (permit,)):
                return None
        floor = evidence.floor
        if (type(floor) is not ProviderFloor or floor.day != hour.date().isoformat()
                or floor.month != hour.strftime("%Y-%m") or type(floor.records) is not int
                or type(floor.requests) is not int or not 0 <= floor.records <= FREE_TIER_RECORD_ALLOWANCE
                or not 0 <= floor.requests <= DAILY_REQUEST_CAP):
            return None
        request = response.request
        url = request.url
        if (type(evidence.exact_url) is not httpx.URL or url != evidence.exact_url or url.scheme != "https"
                or url.host != "api.headcountlabs.com" or url.port is not None or url.userinfo or url.fragment
                or url.path != "/v1/jobs"):
            return None
        query = url.params.multi_items()
        limits = url.params.get_list("limit")
        if len({name for name, _ in query}) != len(query) or len(limits) != 1 or _uint(limits[0]) != permit.max_records:
            return None
        auth = request.headers.get_list("Authorization")
        fingerprint = evidence.account_key_sha256
        if (type(fingerprint) is not str or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
                or len(auth) != 1 or not auth[0].startswith("Bearer ") or "," in auth[0]
                or not auth[0][7:] or any(ch.isspace() for ch in auth[0][7:])
                or not hmac.compare_digest(hashlib.sha256(auth[0][7:].encode()).hexdigest(), fingerprint)):
            return None
        _check_response_freshness(response, sent, received)
        if _header(response, "X-Data-Requests-Window") != "day":
            return None
        requests = _triad(response, "X-Data-Requests", DAILY_REQUEST_CAP)
        records = _triad(response, "X-Data-Records", FREE_TIER_RECORD_ALLOWANCE)
        if (requests < floor.requests or records < floor.records
                or _canonical_utc(_header(response, "X-Data-Records-Reset")) != _month_reset(sent)
                or len(response.content) > 2 * 1024 * 1024):
            return None
        body = _unique_json(response)
        if not isinstance(body, dict) or not isinstance(body.get("data"), list) or any(not isinstance(row, dict) for row in body["data"]):
            return None
        # Explicit list charge is mandatory; an empty list alone proves no debit.
        actual = max(_uint(_header(response, "X-Data-Records-Charged")), len(body["data"]))
        if actual > records:
            return None
        # Do not hide an over-return: the existing settlement halts on that.
        return VerifiedUsageResponse(ProviderFloor(floor.day, floor.month, records, requests), actual)
    except (TypeError, ValueError, RuntimeError, AttributeError, OverflowError, RecursionError):
        return None
