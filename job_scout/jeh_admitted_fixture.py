"""Thin disposable composition of JEH feed discovery, bounded resolver, and common writer.

Reuses the existing persistent 1-hour-per-feed reservation in
``source_discovery_cursors`` (``free-index:jobseveryhour``), strict JEH MCP
``get_job`` contract validation (``job_scout.jeh_resolver``), and the shared
``persist_admitted_free_index_core_leads(..., expected_source="jobseveryhour")``
writer. Does **not** alter ``shared_index_quota.py`` or ``shared_quota_v2_*``;
live activation and any v2 JEH quota bucket remain separate gates.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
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
from job_scout.jeh_resolver import (
    JehResolutionResult,
    build_resolved_jeh_lead,
    extract_jeh_apply_url_from_mcp_result,
)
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
    resolver_responses: Mapping[str, Mapping[str, Any]] | None = None,
    resolver_fn: Callable[[str], Mapping[str, Any]] | None = None,
    max_resolutions: int = 0,
    enabled: bool = False,
) -> dict[str, Any]:
    """Fetch one JEH feed honoring the 1-hr fence, resolve bounded leads, and reuse shared writer."""
    held: dict[str, Any] = {
        "source": "jobseveryhour",
        "status": "authority_held",
        "index_requests": 0,
        "raw_records": 0,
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
        or (resolver_responses is not None and resolver_fn is not None)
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
    resolutions_attempted = 0
    resolutions_succeeded = 0
    can_resolve = (resolver_responses is not None or resolver_fn is not None) and max_resolutions > 0

    for lead in fetched.leads:
        if (
            lead.status != "needs_employer_url_resolution"
            or not can_resolve
            or resolutions_attempted >= max_resolutions
            or lead.record_id in attempted_ids
        ):
            resolved_leads.append(lead)
            resolution_statuses[lead.status] += 1
            continue

        attempted_ids.add(lead.record_id)
        job_ref = lead.intermediary_url or lead.record_id
        rpc_payload: Mapping[str, Any] | None
        if resolver_responses is not None:
            rpc_payload = resolver_responses.get(lead.record_id) or resolver_responses.get(job_ref)
            if rpc_payload is None:
                resolution = JehResolutionResult(
                    job_ref=job_ref, status="unproved_output_schema", error="no_fixture_response"
                )
            else:
                resolutions_attempted += 1
                resolution = extract_jeh_apply_url_from_mcp_result(job_ref, rpc_payload)
        else:
            assert resolver_fn is not None
            resolutions_attempted += 1
            try:
                rpc_payload = resolver_fn(job_ref)
            except (RuntimeError, ValueError, TypeError, KeyError, OSError):
                resolution = JehResolutionResult(
                    job_ref=job_ref, status="resolver_error", error="resolver_exception"
                )
            else:
                resolution = extract_jeh_apply_url_from_mcp_result(job_ref, rpc_payload)

        if resolution.status == "resolved_candidate":
            resolutions_succeeded += 1
        upgraded = build_resolved_jeh_lead(lead, resolution)
        resolved_leads.append(upgraded)
        resolution_statuses[resolution.status] += 1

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
        "resolutions_attempted": resolutions_attempted,
        "resolutions_succeeded": resolutions_succeeded,
        "resolution_statuses": dict(sorted(resolution_statuses.items())),
        "status": "fixture_routed" if not routed.get("authority_held") else "authority_held",
    }
