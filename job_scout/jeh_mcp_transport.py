"""Shared bounded JEH MCP Streamable HTTP session executor (fixture-only; real calls fail closed).

No public live-mode entry point, env-flag bypass, or caller-supplied
authorization object exists in this module. Every real JEH MCP request must
enter exclusively through the existing trusted shared admission and atomic
quota reservation ledger — which does **not** currently admit
``"jobseveryhour"`` (v1 admits ``headcountlabs``/``pegel``; v2 preview admits
``headcountlabs``/``pegel``/``yubhub`` and explicitly holds
``free-index:jobseveryhour``). Until a reviewed trusted shared admission and
atomic quota reservation exists for JEH, real execution fails closed with zero
network requests.

Safety guarantees enforced on every fixture session:
- Exact sequence: ``initialize`` -> ``notifications/initialized`` ->
  ``tools/list`` -> bounded ``tools/call get_job`` -> conditional ``DELETE``
  cleanup if and only if ``initialize`` issued a valid ``Mcp-Session-Id``.
- Strict ``_fixture_client`` boundary (``httpx.MockTransport`` only,
  ``follow_redirects=False``, ``trust_env=False``, no ambient env/auth/cookies/
  hooks/mounts/params), response size cap (``MAX_RESPONSE_BYTES``), strict JSON
  object decoding (no duplicate keys or non-standard JSON constants), and
  ``MCP-Protocol-Version`` header checks.
- **Any mid-session ``Mcp-Session-Id`` change** (stateless -> stateful,
  stateful -> different ID, duplicate/malformed header), **cleanup failure**
  (non-200/202/204 ``DELETE``, redirect, exception, changed header, or
  exhausted cleanup budget), **or rate limit** (HTTP 429 or 403+``Retry-After``)
  **holds every candidate** from the session so zero employer GETs and zero
  promotions occur.
- Duplicate ``record_id`` or canonical slug entries within a session are never
  replayed against ``get_job``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from job_scout.free_job_indexes import (
    JEH_DEFAULT_COOLDOWN_SECONDS,
    MAX_COOLDOWN_SECONDS,
    MAX_RESPONSE_BYTES,
    FreeIndexLead,
    _fixture_client,
    _fixture_store,
    _parse_retry_after,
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
    extract_jeh_apply_url_from_mcp_result,
    jeh_job_slug,
    validate_jeh_job_ref,
    verify_jeh_mcp_handshake,
)
from job_scout.pegel_fixture_session import _reject_json_constant
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.source_discovery import SourceDiscoveryStore, _begin_write

_MCP_BASE_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": JEH_MCP_PROTOCOL_VERSION,
}

# Populated only when a reviewed trusted shared admission & atomic quota
# reservation implementation explicitly admits "jobseveryhour". Empty today,
# so real MCP requests always fail closed with zero sends.
_TRUSTED_SHARED_JEH_ADMISSION_TYPES: tuple[type, ...] = ()


@dataclass(frozen=True)
class JehMcpSessionOutcome:
    """Complete auditable result of one bounded JEH MCP session."""

    mode: str  # "fixture" | "shared_admission"
    status: str  # ok | authority_held | shared_admission_unavailable | handshake_failed | session_id_changed | cleanup_failed | rate_limited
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


def _is_trusted_shared_jeh_admission(shared_admission: Any) -> bool:
    """Only accept a reviewed shared admission instance that atomically admits ``jobseveryhour``."""
    return bool(
        _TRUSTED_SHARED_JEH_ADMISSION_TYPES
        and type(shared_admission) in _TRUSTED_SHARED_JEH_ADMISSION_TYPES
    )


def _fixture_cooldown_until(row: Any) -> datetime | None:
    if row is None:
        return None
    payload = json.loads(row["crawl_id"], object_pairs_hook=_unique_json_pairs,
                         parse_constant=_reject_json_constant)
    until = datetime.fromisoformat(payload["until"])
    if until.utcoffset() is None:
        raise ValueError("fixture cooldown timestamp is not timezone aware")
    return until.astimezone(UTC)


def _fixture_cooldown_active(store: SourceDiscoveryStore, now: datetime) -> bool:
    row = store.get_cursor(discovery_source="free-index:jobseveryhour", query_id="__cooldown__")
    try:
        until = _fixture_cooldown_until(row)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return True
    return until is not None and now.astimezone(UTC) < until


def _record_fixture_cooldown(store: SourceDiscoveryStore, now: datetime, response: httpx.Response) -> None:
    """Extend only the local JEH fixture cooldown under the existing cursor write lock."""
    if not _fixture_store(store) or type(now) is not datetime or now.utcoffset() is None:
        raise ValueError("fixture cooldown authority unavailable")
    at = now.astimezone(UTC)
    delay = _parse_retry_after(response.headers.get("Retry-After"), at, JEH_DEFAULT_COOLDOWN_SECONDS)
    until = at + timedelta(seconds=min(max(delay, 1), MAX_COOLDOWN_SECONDS))
    with store.repository.connect() as connection:
        _begin_write(connection)
        existing = connection.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            ("free-index:jobseveryhour", "__cooldown__"),
        ).fetchone()
        previous = _fixture_cooldown_until(existing)
        if previous is not None:
            until = max(until, previous)
        payload = json.dumps({"until": until.isoformat(), "reason": "mcp_http_429",
                              "seconds": int((until - at).total_seconds())},
                             sort_keys=True, separators=(",", ":"))
        connection.execute(
            "INSERT INTO source_discovery_cursors "
            "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
            "crawl_id=excluded.crawl_id,updated_at=excluded.updated_at",
            ("free-index:jobseveryhour", "__cooldown__", payload, 0, 1, at.isoformat()),
        )


def _execute_mcp_session_requests(
    leads: Sequence[FreeIndexLead],
    *,
    client: httpx.Client,
    mode: str,
    max_resolutions: int,
    max_mcp_requests: int,
    allow_unproved_fixture: bool,
    shared_admission: Any = None,
    store: SourceDiscoveryStore | None = None,
    now: datetime | None = None,
) -> JehMcpSessionOutcome:
    """Internal bounded MCP executor; refuses non-fixture calls without trusted shared admission."""
    if mode == "fixture":
        if shared_admission is not None:
            raise ValueError("fixture mode does not accept shared_admission")
    else:
        if not _is_trusted_shared_jeh_admission(shared_admission):
            raise ValueError("trusted shared admission and atomic quota reservation required for real MCP requests")
        if allow_unproved_fixture is not False:
            raise ValueError("real MCP mode cannot enable allow_unproved_fixture")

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
        or type(max_resolutions) is not int
        or not 1 <= max_resolutions <= MAX_RUN_REQUESTS
        or type(max_mcp_requests) is not int
        or not 4 <= max_mcp_requests <= MAX_RUN_REQUESTS
        or type(allow_unproved_fixture) is not bool
        or (store is None) != (now is None)
        or (
            store is not None and (
                not _fixture_store(store)
                or type(now) is not datetime
                or now.utcoffset() is None
            )
        )
        or (store is not None and _fixture_cooldown_active(store, now))
        or not _fixture_client(client)
        or client.is_closed
        or client.follow_redirects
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
            held_reason=None if not has_unresolved else "fixture_authority_unavailable",
        )

    def _record_429(resp: httpx.Response) -> None:
        nonlocal rate_limited
        rate_limited = True
        if store is not None and now is not None:
            _record_fixture_cooldown(store, now, resp)

    def _client_ok() -> bool:
        return _fixture_client(client) and not client.is_closed and not client.follow_redirects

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
                        and _client_ok()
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
                            if notif_ok and _client_ok():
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

            if not _client_ok():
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
            elif not _client_ok():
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
                    elif _is_rate_limited(del_resp):
                        _record_429(del_resp)
                        cleanup_failed = True
                        cleanup_error = "cleanup_rate_limited"
                        if not del_sid_ok:
                            session_id_changed = True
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


def run_jeh_mcp_session(
    leads: Sequence[FreeIndexLead],
    *,
    client: httpx.Client,
    mode: str = "fixture",
    max_resolutions: int,
    max_mcp_requests: int,
    allow_unproved_fixture: bool = False,
    store: SourceDiscoveryStore | None = None,
    now: datetime | None = None,
) -> JehMcpSessionOutcome:
    """Execute one bounded fixture-only JEH MCP session; rejects any non-fixture mode."""
    if mode != "fixture":
        raise ValueError("direct live MCP calls are forbidden; use trusted shared admission")
    return _execute_mcp_session_requests(
        leads,
        client=client,
        mode="fixture",
        max_resolutions=max_resolutions,
        max_mcp_requests=max_mcp_requests,
        allow_unproved_fixture=allow_unproved_fixture,
        shared_admission=None,
        store=store,
        now=now,
    )


def execute_jeh_mcp_with_shared_admission(
    leads: Sequence[FreeIndexLead],
    *,
    shared_admission: Any = None,
) -> tuple[list[FreeIndexLead], JehMcpSessionOutcome]:
    """Fail-closed seam for real JEH MCP requests via trusted shared admission and atomic quota.

    Always returns ``status="shared_admission_unavailable"`` with zero requests
    sent until a reviewed trusted shared admission and atomic quota reservation
    explicitly admits ``"jobseveryhour"``. Arbitrary caller-supplied
    authorization objects, env flags, and direct transports are rejected.
    """
    if not _is_trusted_shared_jeh_admission(shared_admission):
        return list(leads), JehMcpSessionOutcome(
            mode="shared_admission",
            status="shared_admission_unavailable",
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
            held_reason="trusted_shared_jeh_admission_missing",
        )
    # Unreachable until a reviewed trusted admission type is registered.
    raise ValueError("trusted shared JEH admission executor not wired")
