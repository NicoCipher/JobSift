"""Shared bounded JEH MCP Streamable HTTP transport (fixture + default-off live).

Provides one session executor reused by both the offline fixture composition
(``job_scout.jeh_admitted_fixture``) and the default-off live MCP resolver
entry point (``resolve_jeh_leads_live``).

Safety guarantees enforced on every session:
- Exact sequence: ``initialize`` -> ``notifications/initialized`` ->
  ``tools/list`` -> bounded ``tools/call get_job`` -> conditional ``DELETE``
  cleanup if and only if ``initialize`` issued a valid ``Mcp-Session-Id``.
- ``follow_redirects=False``, ``trust_env=False``, ``retries=0``, response size
  cap (``MAX_RESPONSE_BYTES``), strict JSON object decoding (no duplicate keys,
  no non-standard JSON constants), and ``MCP-Protocol-Version`` header checks.
- **Any mid-session ``Mcp-Session-Id`` change** (stateless -> stateful,
  stateful -> different ID, duplicate/malformed header) **or cleanup failure**
  (non-200/202/204 ``DELETE``, redirect, exception, changed header, or
  unavailable cleanup budget) **holds every candidate** from the session so
  zero employer GETs and zero promotions occur.
- Live mode is **default-off**: requires explicit ``enabled=True``,
  ``JOBSIFT_JEH_LIVE_MCP_ENABLED=true``, and a ``JehLiveMcpAuthorization`` bound
  to ``SourceDiscoveryStore`` (reusing ``free-index:jobseveryhour`` cooldowns,
  atomic one-shot run reservations, and read-only inspection of the shared
  ``shared_index_quota`` halt state without modifying v1/v2 quota schemas).
- Unproved MCP output stays held in live mode (``allow_unproved_fixture`` is
  hard-coded ``False`` in live mode).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from job_scout.free_job_indexes import (
    JEH_DEFAULT_COOLDOWN_SECONDS,
    MAX_RESPONSE_BYTES,
    FreeIndexLead,
    _cooldown_active,
    _fixture_client,
    _fixture_store,
    _parse_retry_after,
    _set_cooldown,
    is_index_enabled,
)
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
)
from job_scout.jeh_resolver import (
    JEH_MCP_ENDPOINT,
    JEH_MCP_PROTOCOL_VERSION,
    JehMcpContract,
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
from job_scout.storage.source_discovery import (
    SHARED_INDEX_QUOTA_SOURCE,
    SourceDiscoveryStore,
    _begin_write,
)
from job_scout.storage.sqlite import SQLiteRepository

JEH_LIVE_MCP_ENV_FLAG = "JOBSIFT_JEH_LIVE_MCP_ENABLED"
JEH_DEFAULT_MCP_TIMEOUT_SECONDS = 15.0
_MCP_RUN_CURSOR_PREFIX = "mcp-run:"
_MCP_BASE_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": JEH_MCP_PROTOCOL_VERSION,
}


@dataclass(frozen=True)
class JehLiveMcpAuthorization:
    """Explicit bounded authorization for one default-off live JEH MCP session."""

    scope_id: str
    store: SourceDiscoveryStore
    now: datetime
    remaining_shared_requests: int
    max_mcp_requests: int
    max_resolutions: int
    timeout_seconds: float = JEH_DEFAULT_MCP_TIMEOUT_SECONDS


@dataclass(frozen=True)
class JehMcpSessionOutcome:
    """Complete auditable result of one bounded JEH MCP session."""

    mode: str  # "fixture" | "live"
    status: str  # ok | disabled_by_default | authority_held | quota_halted | cooldown_active | run_already_reserved | handshake_failed | session_id_changed | cleanup_failed | rate_limited
    handshake_verified: bool
    requests_sent: int
    cleanup_requests_sent: int
    cleanup_failed: bool
    cleanup_error: str | None
    session_id_changed: bool
    rate_limited: bool
    resolutions_attempted: int
    contract: JehMcpContract | None
    resolutions: dict[str, JehResolutionResult]
    held_reason: str | None = None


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


def read_mcp_session_id(response: httpx.Response) -> tuple[str | None, bool]:
    """Read a single clean ``Mcp-Session-Id`` header; reject duplicates or malformed values."""
    values = response.headers.get_list("mcp-session-id")
    if not values:
        return None, True
    if len(values) != 1:
        return None, False
    cleaned = values[0].strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return None, False
    return cleaned, True


def session_id_matches(expected: str | None, response: httpx.Response) -> tuple[bool, str | None]:
    """Verify a subsequent response did not introduce, mutate, or duplicate ``Mcp-Session-Id``."""
    seen, valid = read_mcp_session_id(response)
    if not valid:
        return False, None
    if expected is None:
        return (seen is None), seen
    if seen is not None and seen != expected:
        return False, seen
    return True, seen


def parse_mcp_json_response(response: httpx.Response) -> tuple[Mapping[str, Any] | None, str | None]:
    """Strictly validate one MCP Streamable HTTP JSON response."""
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


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429 or (
        response.status_code == 403 and "Retry-After" in response.headers
    )


def _shared_quota_halted(store: SourceDiscoveryStore) -> bool:
    """Read-only check of the shared index quota ledger halt flag (never writes v1/v2 state)."""
    row = store.get_cursor(discovery_source=SHARED_INDEX_QUOTA_SOURCE, query_id="__state__")
    if not row:
        return False
    raw = row.get("crawl_id")
    if not isinstance(raw, str) or not raw.startswith("{"):
        return True
    try:
        state = json.loads(raw)
    except ValueError:
        return True
    return not isinstance(state, dict) or state.get("halted") is True


def _reserve_live_mcp_run(
    store: SourceDiscoveryStore,
    *,
    scope_id: str,
    max_mcp_requests: int,
    now: datetime,
) -> tuple[bool, str | None]:
    """Atomically reserve one bounded JEH live MCP run in ``source_discovery_cursors``."""
    key = f"{_MCP_RUN_CURSOR_PREFIX}{scope_id}"
    current = now.astimezone(UTC)
    with store.repository.connect() as connection:
        _begin_write(connection)
        existing = connection.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            ("free-index:jobseveryhour", key),
        ).fetchone()
        if existing is not None:
            return False, "run_already_reserved"
        payload = json.dumps(
            {
                "reserved_at": current.isoformat(),
                "max_mcp_requests": max_mcp_requests,
                "status": "reserved",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        connection.execute(
            "INSERT INTO source_discovery_cursors "
            "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?)",
            ("free-index:jobseveryhour", key, payload, 0, 1, current.isoformat()),
        )
    return True, None


def _client_boundary_ok(client: httpx.Client, *, mode: str) -> bool:
    if mode == "fixture":
        return _fixture_client(client) and not client.is_closed and not client.follow_redirects
    return (
        type(client) is httpx.Client
        and not client.is_closed
        and client.follow_redirects is False
        and client.trust_env is False
        and client.auth is None
        and not client.cookies
        and not client.params
        and not client._mounts
        and not any(client.event_hooks.values())
    )


def _hold_all_resolutions(
    resolutions: dict[str, JehResolutionResult],
    *,
    error_reason: str,
) -> dict[str, JehResolutionResult]:
    held: dict[str, JehResolutionResult] = {}
    for record_id, res in resolutions.items():
        if res.status == "resolved_candidate":
            held[record_id] = JehResolutionResult(
                job_ref=res.job_ref,
                record_id=res.record_id,
                status="resolver_error",
                echoed_slug=res.echoed_slug,
                rpc_identity_verified=res.rpc_identity_verified,
                contract_verified=res.contract_verified,
                listing_echo_verified=res.listing_echo_verified,
                output_schema_proved=False,
                error=error_reason,
            )
        else:
            held[record_id] = res
    return held


def _is_live_mcp_enabled(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit is True and os.getenv(JEH_LIVE_MCP_ENV_FLAG, "").strip().casefold() == "true"
    return (
        is_index_enabled("jobseveryhour")
        and os.getenv(JEH_LIVE_MCP_ENV_FLAG, "").strip().casefold() == "true"
    )


def run_jeh_mcp_session(
    leads: Sequence[FreeIndexLead],
    *,
    client: httpx.Client,
    mode: str,
    max_resolutions: int,
    max_mcp_requests: int,
    allow_unproved_fixture: bool = False,
    store: SourceDiscoveryStore | None = None,
    now: datetime | None = None,
) -> JehMcpSessionOutcome:
    """Execute one bounded JEH MCP session over ``client`` (shared by fixture and live paths)."""
    if mode not in {"fixture", "live"}:
        raise ValueError("invalid JEH MCP transport mode")
    if mode == "live" and allow_unproved_fixture is not False:
        raise ValueError("live JEH MCP mode cannot enable allow_unproved_fixture")

    resolutions: dict[str, JehResolutionResult] = {}
    attempted_ids: set[str] = set()
    attempted_slugs: set[str] = set()
    requests_sent = 0
    cleanup_requests_sent = 0
    cleanup_failed = False
    cleanup_error: str | None = None
    session_id_changed = False
    rate_limited = False
    handshake_verified = False
    resolutions_attempted = 0
    contract: JehMcpContract | None = None
    session_id: str | None = None

    has_unresolved = any(
        type(lead) is FreeIndexLead and lead.status == "needs_employer_url_resolution"
        for lead in leads
    )
    if (
        not has_unresolved
        or max_resolutions <= 0
        or max_mcp_requests < 4
        or not _client_boundary_ok(client, mode=mode)
    ):
        return JehMcpSessionOutcome(
            mode=mode,
            status="ok" if not has_unresolved else "authority_held",
            handshake_verified=False,
            requests_sent=0,
            cleanup_requests_sent=0,
            cleanup_failed=False,
            cleanup_error=None,
            session_id_changed=False,
            rate_limited=False,
            resolutions_attempted=0,
            contract=None,
            resolutions={},
        )

    def _record_429(resp: httpx.Response) -> None:
        nonlocal rate_limited
        rate_limited = True
        if store is not None and now is not None:
            delay = _parse_retry_after(
                resp.headers.get("Retry-After"), now, JEH_DEFAULT_COOLDOWN_SECONDS
            )
            _set_cooldown(store, "jobseveryhour", now=now, seconds=delay, reason="mcp_http_429")

    try:
        # 1. initialize
        try:
            requests_sent += 1
            init_resp = client.post(
                JEH_MCP_ENDPOINT,
                json=build_jeh_initialize_rpc(request_id=1),
                headers=_mcp_headers(None),
            )
            if _is_rate_limited(init_resp):
                _record_429(init_resp)
            else:
                sid, sid_valid = read_mcp_session_id(init_resp)
                if not sid_valid:
                    session_id_changed = True
                else:
                    session_id = sid
                    init_json, init_err = parse_mcp_json_response(init_resp)
                    if (
                        init_err is None
                        and init_json is not None
                        and requests_sent + 2 <= max_mcp_requests
                        and _client_boundary_ok(client, mode=mode)
                    ):
                        # 2. notifications/initialized
                        requests_sent += 1
                        notif_resp = client.post(
                            JEH_MCP_ENDPOINT,
                            json=build_jeh_initialized_notification(),
                            headers=_mcp_headers(session_id),
                        )
                        sid_ok, _ = session_id_matches(session_id, notif_resp)
                        if _is_rate_limited(notif_resp):
                            _record_429(notif_resp)
                        elif not sid_ok:
                            session_id_changed = True
                        else:
                            notif_ok = (
                                not notif_resp.history
                                and notif_resp.request.method == "POST"
                                and str(notif_resp.request.url) == JEH_MCP_ENDPOINT
                                and notif_resp.status_code in {200, 202, 204}
                            )
                            if notif_ok and _client_boundary_ok(client, mode=mode):
                                # 3. tools/list
                                requests_sent += 1
                                tools_resp = client.post(
                                    JEH_MCP_ENDPOINT,
                                    json=build_jeh_tools_list_rpc(request_id=2),
                                    headers=_mcp_headers(session_id),
                                )
                                sid_ok, _ = session_id_matches(session_id, tools_resp)
                                if _is_rate_limited(tools_resp):
                                    _record_429(tools_resp)
                                elif not sid_ok:
                                    session_id_changed = True
                                else:
                                    tools_json, tools_err = parse_mcp_json_response(tools_resp)
                                    if tools_err is None and tools_json is not None:
                                        contract = verify_jeh_mcp_handshake(
                                            init_json,
                                            tools_json,
                                            init_request_id=1,
                                            tools_request_id=2,
                                            session_id=session_id,
                                        )
                                        handshake_verified = contract is not None
        except (httpx.HTTPError, ValueError, TypeError):
            contract = None
            handshake_verified = False

        # Reserve 1 request slot for DELETE cleanup if initialize opened a session.
        call_budget_ceiling = max_mcp_requests - (1 if session_id is not None else 0)

        for lead in leads:
            if (
                session_id_changed
                or rate_limited
                or contract is None
                or type(lead) is not FreeIndexLead
                or lead.status != "needs_employer_url_resolution"
                or resolutions_attempted >= max_resolutions
                or requests_sent >= call_budget_ceiling
                or lead.record_id in attempted_ids
            ):
                continue

            if not _client_boundary_ok(client, mode=mode):
                break

            job_ref = validate_jeh_job_ref(lead.intermediary_url or lead.record_id)
            slug = jeh_job_slug(job_ref)
            lead_slug = jeh_job_slug(lead.record_id)
            if job_ref is None or slug is None or lead_slug != slug or slug in attempted_slugs:
                resolutions[lead.record_id] = JehResolutionResult(
                    job_ref=lead.intermediary_url or lead.record_id,
                    record_id=lead.record_id,
                    status="listing_mismatch",
                    contract_verified=True,
                    error="lead_job_ref_mismatch",
                )
                continue

            attempted_ids.add(lead.record_id)
            attempted_slugs.add(slug)
            resolutions_attempted += 1
            request_id = 2 + resolutions_attempted
            requests_sent += 1
            try:
                call_resp = client.post(
                    JEH_MCP_ENDPOINT,
                    json=build_jeh_get_job_rpc(job_ref, request_id=request_id),
                    headers=_mcp_headers(session_id),
                )
                sid_ok, _ = session_id_matches(session_id, call_resp)
                if _is_rate_limited(call_resp):
                    _record_429(call_resp)
                    resolutions[lead.record_id] = JehResolutionResult(
                        job_ref=job_ref,
                        record_id=lead.record_id,
                        status="resolver_error",
                        contract_verified=True,
                        error="rate_limited",
                    )
                    break
                if not sid_ok:
                    session_id_changed = True
                    resolutions[lead.record_id] = JehResolutionResult(
                        job_ref=job_ref,
                        record_id=lead.record_id,
                        status="resolver_error",
                        contract_verified=True,
                        error="session_id_changed",
                    )
                    break

                call_json, call_err = parse_mcp_json_response(call_resp)
                if call_err is not None or call_json is None:
                    resolutions[lead.record_id] = JehResolutionResult(
                        job_ref=job_ref,
                        record_id=lead.record_id,
                        status="resolver_error",
                        contract_verified=True,
                        error=call_err or "mcp_call_failed",
                    )
                else:
                    resolutions[lead.record_id] = extract_jeh_apply_url_from_mcp_result(
                        job_ref,
                        call_json,
                        expected_request_id=request_id,
                        contract=contract,
                        expected_lead=lead,
                        allow_unproved_fixture=allow_unproved_fixture,
                    )
            except (httpx.HTTPError, ValueError, TypeError):
                resolutions[lead.record_id] = JehResolutionResult(
                    job_ref=job_ref,
                    record_id=lead.record_id,
                    status="resolver_error",
                    contract_verified=True,
                    error="mcp_transport_error",
                )
    finally:
        if session_id is not None:
            if requests_sent >= max_mcp_requests:
                cleanup_failed = True
                cleanup_error = "cleanup_budget_exhausted"
            elif not _client_boundary_ok(client, mode=mode):
                cleanup_failed = True
                cleanup_error = "cleanup_unavailable"
            else:
                requests_sent += 1
                cleanup_requests_sent += 1
                try:
                    del_resp = client.delete(JEH_MCP_ENDPOINT, headers=_mcp_headers(session_id))
                    del_sid_ok, _ = session_id_matches(session_id, del_resp)
                    if del_resp.history:
                        cleanup_failed = True
                        cleanup_error = "cleanup_redirect_not_allowed"
                    elif (
                        del_resp.request.method != "DELETE"
                        or str(del_resp.request.url) != JEH_MCP_ENDPOINT
                    ):
                        cleanup_failed = True
                        cleanup_error = "cleanup_endpoint_mismatch"
                    elif not del_sid_ok:
                        session_id_changed = True
                        cleanup_failed = True
                        cleanup_error = "cleanup_session_id_changed"
                    elif del_resp.status_code not in {200, 202, 204}:
                        cleanup_failed = True
                        cleanup_error = f"cleanup_http_{del_resp.status_code}"
                except (httpx.HTTPError, ValueError, TypeError):
                    cleanup_failed = True
                    cleanup_error = "cleanup_transport_error"

    held_reason: str | None = None
    status = "ok"
    if session_id_changed:
        held_reason = "session_id_changed"
        status = "session_id_changed"
        resolutions = _hold_all_resolutions(resolutions, error_reason="session_id_changed")
    elif cleanup_failed:
        held_reason = cleanup_error or "cleanup_failed"
        status = "cleanup_failed"
        resolutions = _hold_all_resolutions(resolutions, error_reason="cleanup_failed")
    elif rate_limited:
        held_reason = "rate_limited"
        status = "rate_limited"
        resolutions = _hold_all_resolutions(resolutions, error_reason="rate_limited")
    elif not handshake_verified:
        held_reason = "handshake_failed"
        status = "handshake_failed"

    return JehMcpSessionOutcome(
        mode=mode,
        status=status,
        handshake_verified=handshake_verified,
        requests_sent=requests_sent,
        cleanup_requests_sent=cleanup_requests_sent,
        cleanup_failed=cleanup_failed,
        cleanup_error=cleanup_error,
        session_id_changed=session_id_changed,
        rate_limited=rate_limited,
        resolutions_attempted=resolutions_attempted,
        contract=contract,
        resolutions=resolutions,
        held_reason=held_reason,
    )


def resolve_jeh_leads_live(
    leads: Sequence[FreeIndexLead],
    *,
    authorization: JehLiveMcpAuthorization,
    enabled: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[list[FreeIndexLead], JehMcpSessionOutcome]:
    """Default-off bounded live JEH MCP resolver using shared quota, cooldown, and hold rules.

    Never sends a request unless ``enabled=True`` AND ``JOBSIFT_JEH_LIVE_MCP_ENABLED=true``
    AND ``authorization`` passes store/budget/halt/cooldown/one-shot reservation checks.
    Always keeps unproved MCP output held (``allow_unproved_fixture=False``).
    """
    def _early(status: str, reason: str) -> tuple[list[FreeIndexLead], JehMcpSessionOutcome]:
        return list(leads), JehMcpSessionOutcome(
            mode="live",
            status=status,
            handshake_verified=False,
            requests_sent=0,
            cleanup_requests_sent=0,
            cleanup_failed=False,
            cleanup_error=None,
            session_id_changed=False,
            rate_limited=False,
            resolutions_attempted=0,
            contract=None,
            resolutions={},
            held_reason=reason,
        )

    if not _is_live_mcp_enabled(enabled):
        return _early("disabled_by_default", "live_mcp_disabled")

    if (
        type(authorization) is not JehLiveMcpAuthorization
        or type(authorization.scope_id) is not str
        or not authorization.scope_id.strip()
        or not _fixture_store(authorization.store)
        or type(authorization.now) is not datetime
        or authorization.now.utcoffset() is None
        or type(authorization.remaining_shared_requests) is not int
        or not 0 <= authorization.remaining_shared_requests <= MAX_RUN_REQUESTS
        or type(authorization.max_mcp_requests) is not int
        or not 4 <= authorization.max_mcp_requests <= min(
            authorization.remaining_shared_requests, MAX_RUN_REQUESTS
        )
        or type(authorization.max_resolutions) is not int
        or not 1 <= authorization.max_resolutions <= MAX_RUN_REQUESTS
        or not isinstance(authorization.timeout_seconds, (int, float))
        or isinstance(authorization.timeout_seconds, bool)
        or not 0.1 <= float(authorization.timeout_seconds) <= 30.0
    ):
        return _early("authority_held", "invalid_live_authorization")

    if transport is not None and type(transport) is not httpx.MockTransport:
        return _early("authority_held", "custom_live_transport_rejected")

    if _shared_quota_halted(authorization.store):
        return _early("quota_halted", "shared_quota_halted")

    if _cooldown_active(authorization.store, "jobseveryhour", authorization.now):
        return _early("cooldown_active", "jeh_cooldown_active")

    # Reject stale/empty shared-cursor reservation attempts before opening any socket.
    reserved, reserve_err = _reserve_live_mcp_run(
        authorization.store,
        scope_id=authorization.scope_id.strip(),
        max_mcp_requests=authorization.max_mcp_requests,
        now=authorization.now,
    )
    if not reserved:
        return _early(reserve_err or "run_already_reserved", reserve_err or "run_already_reserved")

    effective_transport: httpx.BaseTransport = (
        transport if transport is not None else httpx.HTTPTransport(retries=0)
    )
    with httpx.Client(
        transport=effective_transport,
        follow_redirects=False,
        trust_env=False,
        timeout=float(authorization.timeout_seconds),
    ) as client:
        outcome = run_jeh_mcp_session(
            leads,
            client=client,
            mode="live",
            max_resolutions=authorization.max_resolutions,
            max_mcp_requests=authorization.max_mcp_requests,
            allow_unproved_fixture=False,
            store=authorization.store,
            now=authorization.now,
        )

    # Persist final session usage back into the existing one-shot cursor row.
    authorization.store.set_cursor(
        discovery_source="free-index:jobseveryhour",
        query_id=f"{_MCP_RUN_CURSOR_PREFIX}{authorization.scope_id.strip()}",
        crawl_id=json.dumps(
            {
                "completed_at": authorization.now.astimezone(UTC).isoformat(),
                "max_mcp_requests": authorization.max_mcp_requests,
                "requests_sent": outcome.requests_sent,
                "cleanup_requests_sent": outcome.cleanup_requests_sent,
                "cleanup_failed": outcome.cleanup_failed,
                "session_id_changed": outcome.session_id_changed,
                "rate_limited": outcome.rate_limited,
                "status": outcome.status,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        page=0,
        pages=1,
        updated_at=authorization.now.astimezone(UTC),
    )

    resolved_leads: list[FreeIndexLead] = []
    for lead in leads:
        res = outcome.resolutions.get(lead.record_id)
        if res is None:
            resolved_leads.append(lead)
            continue
        # Live mode ALWAYS keeps allow_unproved_fixture=False.
        resolved_leads.append(build_resolved_jeh_lead(lead, res, allow_unproved_fixture=False))
    return resolved_leads, outcome


def route_jeh_live_through_shared_pipeline(
    leads: Sequence[FreeIndexLead],
    *,
    repository: SQLiteRepository,
    brief: SearchBrief,
    now: datetime,
    employer_client: httpx.Client,
    approved_companies: dict[str, str],
    direct_verification_state: DirectVerificationRunState,
    authorization: JehLiveMcpAuthorization,
    enabled: bool = False,
    mcp_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Single shared pipeline entry: default-off live MCP resolve -> existing admitted-core writer."""
    resolved_leads, outcome = resolve_jeh_leads_live(
        leads,
        authorization=authorization,
        enabled=enabled,
        transport=mcp_transport,
    )
    if outcome.status != "ok":
        return {
            "source": "jobseveryhour",
            "status": outcome.status,
            "held_reason": outcome.held_reason,
            "mcp_requests_sent": outcome.requests_sent,
            "mcp_cleanup_requests_sent": outcome.cleanup_requests_sent,
            "mcp_cleanup_failed": outcome.cleanup_failed,
            "mcp_session_id_changed": outcome.session_id_changed,
            "mcp_handshake_verified": outcome.handshake_verified,
            "verified_jobs": 0,
            "employer_requests_sent": 0,
            "persisted_jobs": 0,
        }
    remaining_for_employer = max(0, authorization.remaining_shared_requests - outcome.requests_sent)
    routed = persist_admitted_free_index_core_leads(
        resolved_leads,
        repository=repository,
        brief=brief,
        now=now,
        client=employer_client,
        approved_companies=approved_companies,
        direct_verification_state=direct_verification_state,
        remaining_requests=remaining_for_employer,
        expected_source="jobseveryhour",
        enabled=True,
    )
    return {
        **routed,
        "source": "jobseveryhour",
        "status": "live_routed_held" if not routed.get("verified_jobs") else "live_routed",
        "mcp_requests_sent": outcome.requests_sent,
        "mcp_cleanup_requests_sent": outcome.cleanup_requests_sent,
        "mcp_cleanup_failed": outcome.cleanup_failed,
        "mcp_session_id_changed": outcome.session_id_changed,
        "mcp_handshake_verified": outcome.handshake_verified,
    }
