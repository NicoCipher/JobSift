"""Shared-slot coordinator for YubHub and Pegel on the existing v2 quota and core writer.

Composes ``collect_admitted_yubhub_fixture_page`` and
``collect_admitted_pegel_fixture_page`` inside a single scheduled slot so both
sources share:
- one ``FixtureSharedIndexQuotaV2`` ledger (distinct ``hcl_*``, ``yub_*``, and
  ``pegel_*`` counters with strictly monotonic ordinals),
- one ``DirectVerificationRunState`` and shared ``remaining_employer_requests``
  ceiling (cross-source duplicates trigger at most one employer GET),
- strict source-failure isolation (a YubHub 429/unknown holds only YubHub and
  still lets Pegel run unless the shared ledger itself is halted), and
- explicit JEH hold (``jobseveryhour`` never runs and is never aliased).

Fixture-only: no live transport, no new database/table, no new scheduler, no
modification to ``shared_index_quota.py`` or ``shared_quota_v2_*.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from job_scout.free_job_indexes import _fixture_client
from job_scout.headcountlabs_verify import DirectVerificationRunState
from job_scout.pegel_admitted_fixture import collect_admitted_pegel_fixture_page
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.search_brief import SearchBrief
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.storage.shared_quota_v2_fixture import FixtureSharedIndexQuotaV2
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.yubhub_admitted_fixture import collect_admitted_yubhub_fixture_page
from job_scout.yubhub_fixture_session import (
    TrustedYubHubFixtureEvidence,
    YubHubFixturePage,
    YubHubFixtureSession,
)


@dataclass(frozen=True)
class YubHubSlotStep:
    """One YubHub search or facet page inside a shared slot."""

    brief: SearchBrief
    page: YubHubFixturePage
    max_records: int
    search_query: dict[str, Any] | None = None
    facet: tuple[str, str] | None = None


@dataclass(frozen=True)
class PegelSlotStep:
    """One Pegel European city market inside a shared slot."""

    brief: SearchBrief
    market: str
    max_records: int


def _jeh_held_summary() -> dict[str, Any]:
    return {
        "source": "jobseveryhour",
        "status": "held_pending_shared_ledger_admission",
        "index_requests": 0,
        "raw_records": 0,
        "verified_jobs": 0,
        "persisted_jobs": 0,
        "employer_requests_sent": 0,
    }


def _ledger_halted(guard: FixtureSharedIndexQuotaV2) -> bool:
    return guard.diagnostics().get("halted") is True


def run_yubhub_pegel_shared_slot(
    *,
    repository: SQLiteRepository,
    guard: FixtureSharedIndexQuotaV2,
    now: datetime,
    yubhub_index_client: Any,
    pegel_index_client: Any,
    employer_client: Any,
    approved_companies: dict[str, str],
    direct_verification_state: DirectVerificationRunState,
    initial_ordinal: int,
    total_employer_request_cap: int,
    yubhub_egress_sha256: str | None = None,
    pegel_egress_sha256: str | None = None,
    yubhub_steps: tuple[YubHubSlotStep, ...] = (),
    pegel_steps: tuple[PegelSlotStep, ...] = (),
    enabled: bool = False,
) -> dict[str, Any]:
    """Run YubHub pages and Pegel markets through one shared quota ledger and verification state."""
    held: dict[str, Any] = {
        "status": "authority_held",
        "initial_ordinal": initial_ordinal,
        "next_ordinal": initial_ordinal,
        "total_employer_request_cap": total_employer_request_cap,
        "employer_requests_sent": 0,
        "remaining_employer_requests": total_employer_request_cap,
        "yubhub": {"steps": [], "index_requests": 0, "raw_records": 0, "persisted_jobs": 0, "employer_requests_sent": 0, "held_steps": 0},
        "pegel": {"steps": [], "index_requests": 0, "raw_records": 0, "persisted_jobs": 0, "employer_requests_sent": 0, "held_steps": 0},
        "jobseveryhour": _jeh_held_summary(),
    }
    if (
        enabled is not True
        or type(repository) is not SQLiteRepository
        or repository.remote_url
        or type(guard) is not FixtureSharedIndexQuotaV2
        or guard.store.repository is not repository
        or type(now) is not datetime
        or now.utcoffset() is None
        or guard.clock() != now
        or type(direct_verification_state) is not DirectVerificationRunState
        or type(approved_companies) is not dict
        or not approved_companies
        or any(
            type(k) is not str or type(v) is not str or not v.strip()
            for k, v in approved_companies.items()
        )
        or type(initial_ordinal) is not int
        or not 1 <= initial_ordinal < guard.authority.scope.request_cap
        or type(total_employer_request_cap) is not int
        or not 0 <= total_employer_request_cap <= MAX_RUN_REQUESTS
        or type(yubhub_steps) is not tuple
        or type(pegel_steps) is not tuple
        or not _fixture_client(yubhub_index_client)
        or not _fixture_client(pegel_index_client)
        or not _fixture_client(employer_client)
        or len({id(yubhub_index_client), id(pegel_index_client), id(employer_client)}) != 3
        or yubhub_index_client.is_closed
        or pegel_index_client.is_closed
        or employer_client.is_closed
        or yubhub_index_client.follow_redirects
        or pegel_index_client.follow_redirects
        or employer_client.follow_redirects
    ):
        return held

    if yubhub_steps and not yubhub_egress_sha256:
        return held
    if pegel_steps and not pegel_egress_sha256:
        return held

    ordinal = initial_ordinal
    remaining_employer = total_employer_request_cap
    total_employer_sent = 0
    ledger_halted = _ledger_halted(guard)

    yub_summary: dict[str, Any] = {
        "steps": [],
        "index_requests": 0,
        "raw_records": 0,
        "persisted_jobs": 0,
        "employer_requests_sent": 0,
        "held_steps": 0,
    }
    pegel_summary: dict[str, Any] = {
        "steps": [],
        "index_requests": 0,
        "raw_records": 0,
        "persisted_jobs": 0,
        "employer_requests_sent": 0,
        "held_steps": 0,
    }

    # --- YubHub phase (isolated: failure/429 stops YubHub only unless ledger halts) ---
    if yubhub_steps and not ledger_halted:
        assert yubhub_egress_sha256 is not None
        yub_pages = tuple(step.page for step in yubhub_steps)
        if len(set(yub_pages)) != len(yub_pages):
            return held
        for step in yubhub_steps:
            if _ledger_halted(guard):
                ledger_halted = True
                break
            if remaining_employer <= 0 or ordinal >= guard.authority.scope.request_cap:
                yub_summary["steps"].append({"status": "budget_exhausted", "index_requests": 0, "persisted_jobs": 0, "employer_requests_sent": 0})
                yub_summary["held_steps"] += 1
                break
            try:
                yub_session = YubHubFixtureSession(
                    guard,
                    TrustedYubHubFixtureEvidence(
                        ProposedSource.YUBHUB,
                        yubhub_egress_sha256,
                        ordinal,
                        (step.page,),
                    ),
                )
            except ValueError:
                yub_summary["steps"].append({"status": "authority_held", "index_requests": 0, "persisted_jobs": 0, "employer_requests_sent": 0})
                yub_summary["held_steps"] += 1
                break
            res = collect_admitted_yubhub_fixture_page(
                repository=repository,
                brief=step.brief,
                now=now,
                index_client=yubhub_index_client,
                employer_client=employer_client,
                session=yub_session,
                approved_companies=approved_companies,
                direct_verification_state=direct_verification_state,
                max_records=step.max_records,
                remaining_requests=remaining_employer,
                search_query=step.search_query,
                facet=step.facet,
                enabled=True,
            )
            ordinal = yub_session.ordinal
            sent = int(res.get("employer_requests_sent") or 0)
            total_employer_sent += sent
            remaining_employer = max(0, remaining_employer - sent)
            yub_summary["steps"].append(res)
            yub_summary["index_requests"] += int(res.get("index_requests") or 0)
            yub_summary["raw_records"] += int(res.get("raw_records") or 0)
            yub_summary["persisted_jobs"] += int(res.get("persisted_jobs") or 0)
            yub_summary["employer_requests_sent"] += sent
            if res.get("status") != "fixture_routed":
                yub_summary["held_steps"] += 1
                if _ledger_halted(guard):
                    ledger_halted = True
                break

    # --- Pegel phase (independent of YubHub hold, stopped if shared ledger halted) ---
    if pegel_steps and not ledger_halted:
        assert pegel_egress_sha256 is not None
        markets = tuple(step.market for step in pegel_steps)
        if len(set(markets)) != len(markets):
            return held
        for step in pegel_steps:
            if _ledger_halted(guard):
                ledger_halted = True
                break
            if remaining_employer <= 0 or ordinal >= guard.authority.scope.request_cap:
                pegel_summary["steps"].append({"market": step.market, "status": "budget_exhausted", "index_requests": 0, "persisted_jobs": 0, "employer_requests_sent": 0})
                pegel_summary["held_steps"] += 1
                break
            try:
                pegel_session = PegelFixtureSession(
                    guard,
                    TrustedPegelFixtureEvidence(
                        ProposedSource.PEGEL.value,
                        pegel_egress_sha256,
                        guard.authority.scope,
                        now,
                        guard.authority.floor,
                        ordinal,
                        (step.market,),
                    ),
                )
            except ValueError:
                pegel_summary["steps"].append({"market": step.market, "status": "authority_held", "index_requests": 0, "persisted_jobs": 0, "employer_requests_sent": 0})
                pegel_summary["held_steps"] += 1
                break
            res = collect_admitted_pegel_fixture_page(
                repository=repository,
                brief=step.brief,
                now=now,
                index_client=pegel_index_client,
                employer_client=employer_client,
                session=pegel_session,
                approved_companies=approved_companies,
                direct_verification_state=direct_verification_state,
                max_records=step.max_records,
                remaining_requests=remaining_employer,
                market=step.market,
                enabled=True,
            )
            ordinal = pegel_session.ordinal
            sent = int(res.get("employer_requests_sent") or 0)
            total_employer_sent += sent
            remaining_employer = max(0, remaining_employer - sent)
            pegel_summary["steps"].append(res)
            pegel_summary["index_requests"] += int(res.get("index_requests") or 0)
            pegel_summary["raw_records"] += int(res.get("raw_records") or 0)
            pegel_summary["persisted_jobs"] += int(res.get("persisted_jobs") or 0)
            pegel_summary["employer_requests_sent"] += sent
            if res.get("status") != "fixture_routed":
                pegel_summary["held_steps"] += 1
                if _ledger_halted(guard):
                    ledger_halted = True
                break

    if ledger_halted:
        status = "ledger_halted"
    elif yub_summary["held_steps"] or pegel_summary["held_steps"]:
        status = "slot_partial_held"
    else:
        status = "slot_completed"

    return {
        "status": status,
        "initial_ordinal": initial_ordinal,
        "next_ordinal": ordinal,
        "total_employer_request_cap": total_employer_request_cap,
        "employer_requests_sent": total_employer_sent,
        "remaining_employer_requests": remaining_employer,
        "yubhub": yub_summary,
        "pegel": pegel_summary,
        "jobseveryhour": _jeh_held_summary(),
        "quota_diagnostics": guard.diagnostics(),
    }
