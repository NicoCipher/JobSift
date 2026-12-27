"""Thin disposable composition of existing YubHub source and common inventory route.

Mirrors ``job_scout.pegel_admitted_fixture`` so YubHub uses the same
``persist_admitted_free_index_core_leads`` verification, deduplication, and
commit path as Headcount Labs and Pegel. Neither an operational index caller
nor production authority: live entrypoints remain gated until trusted
production v2 quota authority and egress identity exist.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from job_scout.europe_brief_policy import approved_europe_brief
from job_scout.free_job_indexes import _fixture_client, fetch_yubhub
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
)
from job_scout.search_brief import SearchBrief
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_private_review import _region_scope
from job_scout.yubhub_fixture_session import YubHubFixtureSession


def collect_admitted_yubhub_fixture_page(
    *,
    repository: SQLiteRepository,
    brief: SearchBrief,
    now: datetime,
    index_client: Any,
    employer_client: Any,
    session: YubHubFixtureSession,
    approved_companies: dict[str, str],
    direct_verification_state: DirectVerificationRunState,
    max_records: int,
    remaining_requests: int,
    search_query: dict[str, Any] | None = None,
    facet: tuple[str, str] | None = None,
    enabled: bool = False,
) -> dict[str, Any]:
    """Run one exact synthetic YubHub page, settled before the shared writer runs."""
    held: dict[str, Any] = {
        "source": "yubhub",
        "status": "authority_held",
        "index_requests": 0,
        "raw_records": 0,
        "verified_jobs": 0,
        "persisted_jobs": 0,
        "employer_requests_sent": 0,
    }
    if (
        enabled is not True
        or type(session) is not YubHubFixtureSession
        or type(repository) is not SQLiteRepository
        or repository.remote_url
        or session.guard.store.repository is not repository
        or type(brief) is not SearchBrief
        or type(now) is not datetime
        or now.utcoffset() is None
        or session.guard.clock() != now
        or session.ordinal != session.evidence.next_ordinal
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
            type(key) is not str or type(value) is not str or not value.strip()
            for key, value in approved_companies.items()
        )
        or type(max_records) is not int
        or not 1 <= max_records <= min(30, session.guard.authority.scope.record_cap)
        or type(remaining_requests) is not int
        or not 1 <= remaining_requests <= MAX_RUN_REQUESTS
        or (search_query is None) == (facet is None)
    ):
        return held

    scope = _region_scope(brief)
    if scope is None or (scope[0] == "eu" and not approved_europe_brief(brief)):
        return held
    region = "us" if scope[0] == "us" else "europe"

    if facet is not None:
        if (
            type(facet) is not tuple
            or len(facet) != 2
            or facet[0] not in {"skill", "category"}
            or type(facet[1]) is not str
            or not facet[1].strip()
        ):
            return held
        facets: tuple[tuple[str, str, str], ...] = ((region, facet[0], facet[1]),)
        searches: tuple[tuple[str, dict[str, Any]], ...] = ()
    else:
        assert search_query is not None
        if type(search_query) is not dict or not search_query:
            return held
        facets = ()
        searches = ((region, dict(search_query)),)

    fetched = fetch_yubhub(
        index_client,
        store=session.guard.store,
        now=now,
        enabled=True,
        facets=facets,
        searches=searches,
        max_requests=1,
        max_records=max_records,
        fixture_session=session,
    )
    report = {**held, "index_requests": fetched.requests_made, "raw_records": fetched.raw_rows}
    # A partial/unknown/rate-limited response or confirmed overrun cannot trigger
    # employer verification. The existing v2 fixture session owns all debits.
    if (
        fetched.source != "yubhub"
        or fetched.requests_made != 1
        or fetched.error is not None
        or fetched.skipped_reason is not None
        or fetched.cooldown_applied
        or type(session.last_confirmed_charge) is not int
        or session.last_confirmed_charge != fetched.raw_rows
        or not 0 <= fetched.raw_rows <= max_records
    ):
        return {**report, "status": "source_held"}

    routed = persist_admitted_free_index_core_leads(
        fetched.leads,
        repository=repository,
        brief=brief,
        now=now,
        client=employer_client,
        approved_companies=approved_companies,
        direct_verification_state=direct_verification_state,
        remaining_requests=remaining_requests,
        expected_source="yubhub",
        enabled=True,
    )
    return {
        **report,
        **routed,
        "status": "fixture_routed" if not routed.get("authority_held") else "authority_held",
    }
