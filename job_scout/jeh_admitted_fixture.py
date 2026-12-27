"""Thin disposable composition of JEH feed discovery, shared MCP transport, and common writer.

Reuses the existing persistent 1-hour-per-feed reservation in
``source_discovery_cursors`` (``free-index:jobseveryhour``), the shared bounded
MCP session executor (``job_scout.jeh_mcp_transport.run_jeh_mcp_session``),
strict JEH MCP ``get_job`` handshake/identity/listing-echo validation
(``job_scout.jeh_resolver``), and the shared
``persist_admitted_free_index_core_leads(..., expected_source="jobseveryhour")``
writer.

Security boundaries:
- **No arbitrary ``resolver_fn`` callable** and no dict shortcut bypassing the
  negotiated MCP handshake.
- Only strict ``httpx.MockTransport`` fixture clients (``_fixture_client``) are
  accepted for ``index_client``, ``mcp_client``, and ``employer_client``.
- ``allow_unproved_fixture_output`` defaults to ``False`` so unproved JEH MCP
  output stays held with zero employer GETs and zero promotions.
- Any mid-session ``Mcp-Session-Id`` change or cleanup failure holds every
  candidate with zero employer GETs and zero promotions.
- Does **not** alter ``shared_index_quota.py`` or ``shared_quota_v2_*``; live
  activation and any v2 JEH quota bucket remain separate gates.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from job_scout.europe_brief_policy import approved_europe_brief
from job_scout.free_job_indexes import (
    _fixture_client,
    _fixture_store,
    fetch_jobseveryhour,
)
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
)
from job_scout.jeh_mcp_transport import run_jeh_mcp_session
from job_scout.jeh_resolver import build_resolved_jeh_lead
from job_scout.search_brief import SearchBrief
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_private_review import _region_scope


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
    """Fetch one JEH feed honoring the 1-hr fence, run bounded MCP fixture session, and reuse shared writer."""
    held: dict[str, Any] = {
        "source": "jobseveryhour",
        "status": "authority_held",
        "index_requests": 0,
        "raw_records": 0,
        "mcp_requests_sent": 0,
        "mcp_cleanup_requests_sent": 0,
        "mcp_cleanup_failed": False,
        "mcp_cleanup_error": None,
        "mcp_session_id_changed": False,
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

    mcp_requests_sent = 0
    mcp_cleanup_requests_sent = 0
    mcp_cleanup_failed = False
    mcp_cleanup_error: str | None = None
    mcp_session_id_changed = False
    mcp_handshake_verified = False
    resolutions_attempted = 0
    resolutions_succeeded = 0
    resolution_statuses: Counter[str] = Counter()
    resolved_leads = []
    session_held = False

    if mcp_client is not None and max_resolutions > 0 and max_mcp_requests >= 4:
        outcome = run_jeh_mcp_session(
            fetched.leads,
            client=mcp_client,
            mode="fixture",
            max_resolutions=max_resolutions,
            max_mcp_requests=max_mcp_requests,
            allow_unproved_fixture=allow_unproved_fixture_output,
            store=store,
            now=now,
        )
        mcp_requests_sent = outcome.requests_sent
        mcp_cleanup_requests_sent = outcome.cleanup_requests_sent
        mcp_cleanup_failed = outcome.cleanup_failed
        mcp_cleanup_error = outcome.cleanup_error
        mcp_session_id_changed = outcome.session_id_changed
        mcp_handshake_verified = outcome.handshake_verified
        resolutions_attempted = outcome.resolutions_attempted
        session_held = outcome.session_id_changed or outcome.cleanup_failed or outcome.rate_limited

        for lead in fetched.leads:
            res = outcome.resolutions.get(lead.record_id)
            if res is None:
                resolved_leads.append(lead)
                resolution_statuses[lead.status] += 1
                continue
            if res.status == "resolved_candidate" and not session_held:
                resolutions_succeeded += 1
            upgraded = build_resolved_jeh_lead(
                lead,
                res,
                allow_unproved_fixture=(allow_unproved_fixture_output and not session_held),
            )
            resolved_leads.append(upgraded)
            resolution_statuses[res.status] += 1
    else:
        for lead in fetched.leads:
            resolved_leads.append(lead)
            resolution_statuses[lead.status] += 1

    if session_held:
        return {
            **report,
            "mcp_requests_sent": mcp_requests_sent,
            "mcp_cleanup_requests_sent": mcp_cleanup_requests_sent,
            "mcp_cleanup_failed": mcp_cleanup_failed,
            "mcp_cleanup_error": mcp_cleanup_error,
            "mcp_session_id_changed": mcp_session_id_changed,
            "mcp_handshake_verified": mcp_handshake_verified,
            "resolutions_attempted": resolutions_attempted,
            "resolutions_succeeded": 0,
            "resolution_statuses": dict(sorted(resolution_statuses.items())),
            "status": "mcp_held",
        }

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
        "mcp_cleanup_failed": mcp_cleanup_failed,
        "mcp_cleanup_error": mcp_cleanup_error,
        "mcp_session_id_changed": mcp_session_id_changed,
        "mcp_handshake_verified": mcp_handshake_verified,
        "resolutions_attempted": resolutions_attempted,
        "resolutions_succeeded": resolutions_succeeded,
        "resolution_statuses": dict(sorted(resolution_statuses.items())),
        "status": "fixture_routed" if not routed.get("authority_held") else "authority_held",
    }
