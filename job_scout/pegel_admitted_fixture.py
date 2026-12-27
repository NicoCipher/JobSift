"""Thin disposable composition of existing Pegel source and common inventory route.

Neither an operational index caller nor production authority. The real manual
and automatic entrypoints remain gated until a trusted source session exists.
"""
from datetime import datetime

from job_scout.europe_brief_policy import approved_europe_brief, explicit_europe_countries
from job_scout.free_job_indexes import _fixture_client, fetch_pegel
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
)
from job_scout.pegel_fixture_session import PegelFixtureSession
from job_scout.search_brief import SearchBrief
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.sqlite import SQLiteRepository

_MARKET_COUNTRY = {
    "berlin": "DE",
    "hamburg": "DE",
    "munich": "DE",
    "paris": "FR",
}


def collect_admitted_pegel_fixture_page(*, repository, brief, now, index_client, employer_client,
                                        session, approved_companies, direct_verification_state,
                                        max_records, remaining_requests, market="berlin", enabled=False):
    """One exact synthetic Pegel market page, settled before the shared writer runs."""
    held = {"source": "pegel", "market": market, "status": "authority_held", "index_requests": 0,
            "raw_records": 0, "verified_jobs": 0, "persisted_jobs": 0,
            "employer_requests_sent": 0}
    if (enabled is not True or type(session) is not PegelFixtureSession
            or type(market) is not str or market not in _MARKET_COUNTRY
            or type(repository) is not SQLiteRepository or repository.remote_url
            or session.guard.store.repository is not repository
            or type(brief) is not SearchBrief or not approved_europe_brief(brief)
            or _MARKET_COUNTRY[market] not in explicit_europe_countries(brief)
            or market not in session.evidence.markets
            or type(now) is not datetime or now.utcoffset() is None or session.guard.clock() != now
            or session.ordinal != session.evidence.next_ordinal
            or not _fixture_client(index_client) or not _fixture_client(employer_client)
            or index_client is employer_client or index_client.is_closed or employer_client.is_closed
            or index_client.follow_redirects or employer_client.follow_redirects
            or type(direct_verification_state) is not DirectVerificationRunState
            or type(approved_companies) is not dict or not approved_companies
            or any(type(key) is not str or type(value) is not str or not value.strip()
                   for key, value in approved_companies.items())
            or type(max_records) is not int or not 1 <= max_records <= min(12, session.evidence.scope.record_cap)
            or type(remaining_requests) is not int or not 1 <= remaining_requests <= MAX_RUN_REQUESTS):
        return held
    fetched = fetch_pegel(index_client, store=session.guard.store, now=now, enabled=True,
                          markets=(market,), max_requests=1, max_records=max_records,
                          fixture_session=session)
    report = {**held, "index_requests": fetched.requests_made, "raw_records": fetched.raw_rows}
    # A partial/unknown response or confirmed overrun cannot trigger employer
    # verification. The existing session owns all pending/confirmed debits.
    if (fetched.source != "pegel" or fetched.requests_made != 1 or fetched.error is not None
            or fetched.skipped_reason is not None or fetched.cooldown_applied
            or type(session.last_confirmed_charge) is not int
            or session.last_confirmed_charge != fetched.raw_rows
            or not 0 <= fetched.raw_rows <= max_records):
        return {**report, "status": "source_held"}
    routed = persist_admitted_free_index_core_leads(
        fetched.leads, repository=repository, brief=brief, now=now, client=employer_client,
        approved_companies=approved_companies, direct_verification_state=direct_verification_state,
        remaining_requests=remaining_requests, expected_source="pegel", enabled=True,
    )
    return {**report, **routed, "status": "fixture_routed" if not routed.get("authority_held") else "authority_held"}
