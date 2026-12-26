"""Thin disposable composition of JEH feed discovery, bounded MCP fixture transport, and common writer.

Reuses the existing persistent 1-hour-per-feed reservation in
``source_discovery_cursors`` (``free-index:jobseveryhour``), strict JEH MCP
``get_job`` handshake/identity/listing-echo validation
(``job_scout.jeh_resolver``), and the shared
``persist_admitted_free_index_core_leads(..., expected_source="jobseveryhour")``
writer.

Security boundaries:
- **No arbitrary ``resolver_fn`` callable** and no dict shortcut bypassing the
  negotiated MCP handshake.
- Only strict ``httpx.MockTransport`` fixture clients (``_fixture_client``) are
  accepted for ``index_client``, ``mcp_client``, and ``employer_client``. No live
  reviewed MCP transport exists in this repository yet.
- ``allow_unproved_fixture_output`` defaults to ``False`` so unproved JEH MCP
  output stays held with zero employer GETs and zero promotions.
- Does **not** alter ``shared_index_quota.py`` or ``shared_quota_v2_*``; live
  activation and any v2 JEH quota bucket remain separate gates.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from job_scout.europe_brief_policy import approved_europe_brief
from job_scout.free_job_indexes import (
    MAX_RESPONSE_BYTES,
    _fixture_client,
    _fixture_store,
    fetch_jobseveryhour,
)
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
)
from job_scout.jeh_resolver import (
    JEH_MCP_ENDPOINT,
    JEH_MCP_PROTOCOL_VERSION,
    JehResolutionResult,
    build_jeh_get_job_rpc,
    build_jeh_initialize_rpc,
    build_jeh_initialized_notification,
    build_jeh_tools_list_rpc,
    build_resolved_jeh_lead,
    extract_jeh_apply_url_from_mcp_result,
    jeh_job_slug,
    validate_jeh_job_ref,
    verify_jeh_mcp_handshake,
)
from job_scout.pegel_fixture_session import _reject_json_constant
from job_scout.search_brief import SearchBrief
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_private_review import _region_scope

_MCP_BASE_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": JEH_MCP_PROTOCOL_VERSION,
}


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _is_json_content_type(response: httpx.Response) -> bool:
    raw = response.headers.get("content-type", "")
    media = raw.split(";", 1)[0].strip().casefold()
    return media == "application/json" or media.endswith("+json")


def _parse_mcp_json_response(response: httpx.Response) -> tuple[Mapping[str, Any] | None, str | None]:
    if response.history:
        return None, "redirect_not_allowed"
    if response.request.method != "POST" or str(response.request.url) != JEH_MCP_ENDPOINT:
        return None, "endpoint_mismatch"
    proto = response.headers.get("mcp-protocol-version")
    if proto is not None and proto.strip() != JEH_MCP_PROTOCOL_VERSION:
        return None, "protocol_header_mismatch"
    if response.status_code != 200:
        return None, f"http_{response.status_code}"
    if len(response.content) > MAX_RESPONSE_BYTES:
        return None, "response_too_large"
    if not _is_json_content_type(response):
        return None, "unsupported_content_type"
    try:
        parsed = json.loads(
            response.content.decode("utf-8"),
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError):
        return None, "invalid_json"
    if not isinstance(parsed, Mapping):
        return None, "non_object_response"
    return parsed, None


def _mcp_headers(session_id: str | None) -> dict[str, str]:
    headers = dict(_MCP_BASE_HEADERS)
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return headers


def collect_admitted_jeh_fixture_page(
    *,
    repository: SQLiteRepository,
    store: SourceDiscoveryStore,
    brief: SearchBrief,
    now: datetime,
    index_client: Any,
    employer_client: Any,
    feed_url: str,
    approved_companies: dict[str, str],
    direct_verification_state: DirectVerificationRunState,
    max_records: int,
    remaining_requests: int,
    mcp_client: Any | None = None,
    max_resolutions: int = 0,
    max_mcp_requests: int = 0,
    allow_unproved_fixture_output: bool = False,
    enabled: bool = False,
) -> dict[str, Any]:
    """Fetch one JEH feed honoring the 1-hr fence, run bounded MCP fixture handshake/calls, and reuse shared writer."""
    held: dict[str, Any] = {
        "source": "jobseveryhour",
        "status": "authority_held",
        "index_requests": 0,
        "raw_records": 0,
        "mcp_requests_sent": 0,
        "mcp_cleanup_requests_sent": 0,
        "mcp_handshake_verified": False,
        "resolutions_attempted": 0,
        "resolutions_succeeded": 0,
        "verified_jobs": 0,
        "persisted_jobs": 0,
        "employer_requests_sent": 0,
    }
    if (
        enabled is not True
        or type(repository) is not SQLiteRepository
        or repository.remote_url
        or not _fixture_store(store)
        or store.repository is not repository
        or type(brief) is not SearchBrief
        or type(now) is not datetime
        or now.utcoffset() is None
        or not _fixture_client(index_client)
        or not _fixture_client(employer_client)
        or index_client is employer_client
        or index_client.is_closed
        or employer_client.is_closed
        or index_client.follow_redirects
        or employer_client.follow_redirects
        or type(direct_verification_state) is not DirectVerificationRunState
        or type(approved_companies) is not dict
        or not approved_companies
        or any(
            type(k) is not str or type(v) is not str or not v.strip()
            for k, v in approved_companies.items()
        )
        or type(max_records) is not int
        or not 1 <= max_records <= 30
        or type(remaining_requests) is not int
        or not 1 <= remaining_requests <= MAX_RUN_REQUESTS
        or type(max_resolutions) is not int
        or not 0 <= max_resolutions <= MAX_RUN_REQUESTS
        or type(max_mcp_requests) is not int
        or not 0 <= max_mcp_requests <= MAX_RUN_REQUESTS
        or type(allow_unproved_fixture_output) is not bool
    ):
        return held

    if mcp_client is not None and (
        not _fixture_client(mcp_client)
        or mcp_client is index_client
        or mcp_client is employer_client
        or mcp_client.is_closed
        or mcp_client.follow_redirects
    ):
        return held

    scope = _region_scope(brief)
    if scope is None or (scope[0] == "eu" and not approved_europe_brief(brief)):
        return held
    region = "us" if scope[0] == "us" else "europe"

    fetched = fetch_jobseveryhour(
        index_client,
        store=store,
        now=now,
        enabled=True,
        feeds=((region, feed_url),),
        max_requests=1,
        max_records=max_records,
    )
    report: dict[str, Any] = {
        **held,
        "index_requests": fetched.requests_made,
        "raw_records": fetched.raw_rows,
    }
    if (
        fetched.source != "jobseveryhour"
        or fetched.requests_made != 1
        or fetched.error is not None
        or fetched.skipped_reason is not None
        or fetched.cooldown_applied
    ):
        return {**report, "status": "source_held", "skipped_reason": fetched.skipped_reason}

    resolved_leads = []
    resolution_statuses: Counter[str] = Counter()
    attempted_ids: set[str] = set()
    attempted_slugs: set[str] = set()
    mcp_requests_sent = 0
    mcp_cleanup_requests_sent = 0
    mcp_handshake_verified = False
    resolutions_attempted = 0
    resolutions_succeeded = 0
    contract = None
    session_id: str | None = None

    has_unresolved = any(lead.status == "needs_employer_url_resolution" for lead in fetched.leads)
    # Handshake needs at least 3 requests: initialize + notifications/initialized + tools/list.
    # Reserve 1 extra slot if calling get_job so callers budget honestly.
    can_attempt_handshake = (
        has_unresolved
        and mcp_client is not None
        and max_resolutions > 0
        and max_mcp_requests >= 4
    )

    try:
        if can_attempt_handshake:
            assert mcp_client is not None
            try:
                if _fixture_client(mcp_client) and not mcp_client.is_closed and not mcp_client.follow_redirects:
                    mcp_requests_sent += 1
                    init_resp = mcp_client.post(
                        JEH_MCP_ENDPOINT,
                        json=build_jeh_initialize_rpc(request_id=1),
                        headers=_mcp_headers(None),
                    )
                    init_json, init_err = _parse_mcp_json_response(init_resp)
                    raw_sid = init_resp.headers.get("mcp-session-id")
                    if raw_sid is not None and raw_sid.strip():
                        session_id = raw_sid.strip()
                    if (
                        init_err is None
                        and init_json is not None
                        and mcp_requests_sent + 2 <= max_mcp_requests
                        and _fixture_client(mcp_client)
                        and not mcp_client.is_closed
                        and not mcp_client.follow_redirects
                    ):
                        mcp_requests_sent += 1
                        notif_resp = mcp_client.post(
                            JEH_MCP_ENDPOINT,
                            json=build_jeh_initialized_notification(),
                            headers=_mcp_headers(session_id),
                        )
                        notif_ok = (
                            not notif_resp.history
                            and notif_resp.request.method == "POST"
                            and str(notif_resp.request.url) == JEH_MCP_ENDPOINT
                            and notif_resp.status_code in {200, 202, 204}
                        )
                        if notif_ok and _fixture_client(mcp_client) and not mcp_client.is_closed and not mcp_client.follow_redirects:
                            mcp_requests_sent += 1
                            tools_resp = mcp_client.post(
                                JEH_MCP_ENDPOINT,
                                json=build_jeh_tools_list_rpc(request_id=2),
                                headers=_mcp_headers(session_id),
                            )
                            tools_json, tools_err = _parse_mcp_json_response(tools_resp)
                            if tools_err is None and tools_json is not None:
                                contract = verify_jeh_mcp_handshake(
                                    init_json,
                                    tools_json,
                                    init_request_id=1,
                                    tools_request_id=2,
                                    session_id=session_id,
                                )
                                mcp_handshake_verified = contract is not None
            except (httpx.HTTPError, ValueError, TypeError):
                contract = None
                mcp_handshake_verified = False

        # Reserve 1 request slot for optional session DELETE cleanup if the server returned Mcp-Session-Id.
        call_budget_ceiling = max_mcp_requests - (1 if session_id else 0)

        for lead in fetched.leads:
            if (
                lead.status != "needs_employer_url_resolution"
                or contract is None
                or mcp_client is None
                or resolutions_attempted >= max_resolutions
                or mcp_requests_sent >= call_budget_ceiling
                or lead.record_id in attempted_ids
            ):
                resolved_leads.append(lead)
                resolution_statuses[lead.status] += 1
                continue

            if not _fixture_client(mcp_client) or mcp_client.is_closed or mcp_client.follow_redirects:
                resolved_leads.append(lead)
                resolution_statuses["authority_held"] += 1
                continue

            job_ref = validate_jeh_job_ref(lead.intermediary_url or lead.record_id)
            slug = jeh_job_slug(job_ref)
            lead_slug = jeh_job_slug(lead.record_id)
            if job_ref is None or slug is None or lead_slug != slug or slug in attempted_slugs:
                resolution = JehResolutionResult(
                    job_ref=lead.intermediary_url or lead.record_id,
                    record_id=lead.record_id,
                    status="listing_mismatch",
                    contract_verified=True,
                    error="lead_job_ref_mismatch",
                )
                upgraded = build_resolved_jeh_lead(
                    lead, resolution, allow_unproved_fixture=allow_unproved_fixture_output
                )
                resolved_leads.append(upgraded)
                resolution_statuses[resolution.status] += 1
                continue

            attempted_ids.add(lead.record_id)
            attempted_slugs.add(slug)
            resolutions_attempted += 1
            request_id = 2 + resolutions_attempted
            mcp_requests_sent += 1
            try:
                call_resp = mcp_client.post(
                    JEH_MCP_ENDPOINT,
                    json=build_jeh_get_job_rpc(job_ref, request_id=request_id),
                    headers=_mcp_headers(session_id),
                )
                call_json, call_err = _parse_mcp_json_response(call_resp)
                if call_err is not None or call_json is None:
                    resolution = JehResolutionResult(
                        job_ref=job_ref,
                        record_id=lead.record_id,
                        status="resolver_error",
                        contract_verified=True,
                        error=call_err or "mcp_call_failed",
                    )
                else:
                    resolution = extract_jeh_apply_url_from_mcp_result(
                        job_ref,
                        call_json,
                        expected_request_id=request_id,
                        contract=contract,
                        expected_lead=lead,
                        allow_unproved_fixture=allow_unproved_fixture_output,
                    )
            except (httpx.HTTPError, ValueError, TypeError):
                resolution = JehResolutionResult(
                    job_ref=job_ref,
                    record_id=lead.record_id,
                    status="resolver_error",
                    contract_verified=True,
                    error="mcp_transport_error",
                )

            if resolution.status == "resolved_candidate":
                resolutions_succeeded += 1
            upgraded = build_resolved_jeh_lead(
                lead, resolution, allow_unproved_fixture=allow_unproved_fixture_output
            )
            resolved_leads.append(upgraded)
            resolution_statuses[resolution.status] += 1
    finally:
        if (
            session_id is not None
            and mcp_client is not None
            and mcp_requests_sent < max_mcp_requests
            and _fixture_client(mcp_client)
            and not mcp_client.is_closed
            and not mcp_client.follow_redirects
        ):
            mcp_requests_sent += 1
            mcp_cleanup_requests_sent += 1
            try:
                mcp_client.delete(JEH_MCP_ENDPOINT, headers=_mcp_headers(session_id))
            except (httpx.HTTPError, ValueError, TypeError):
                pass

    routed = persist_admitted_free_index_core_leads(
        resolved_leads,
        repository=repository,
        brief=brief,
        now=now,
        client=employer_client,
        approved_companies=approved_companies,
        direct_verification_state=direct_verification_state,
        remaining_requests=remaining_requests,
        expected_source="jobseveryhour",
        enabled=True,
    )
    return {
        **report,
        **routed,
        "mcp_requests_sent": mcp_requests_sent,
        "mcp_cleanup_requests_sent": mcp_cleanup_requests_sent,
        "mcp_handshake_verified": mcp_handshake_verified,
        "resolutions_attempted": resolutions_attempted,
        "resolutions_succeeded": resolutions_succeeded,
        "resolution_statuses": dict(sorted(resolution_statuses.items())),
        "status": "fixture_routed" if not routed.get("authority_held") else "authority_held",
    }
