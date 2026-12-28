"""Consume one settled source-only page in disposable storage; no Sheet or Neon.

The protected host must independently verify the source policy, account and
employer authorization before invoking this consumer. The returned ciphertext
is private link evidence, not managed preparation or permission to deliver.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from job_scout.domain.models import SearchBrief
from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_precharged_verification import (
    _authorized,
    _core_held,
    _core_negative_holds,
    _request_deadline,
)
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingSourceOnlyScope,
    produce_recurring_page,
    source_only_local_environment,
)
from job_scout.headcountlabs_verify import _PrivateNegativeScope, verify_and_route_leads
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_link_report import (
    seal_private_link_report,
    validate_private_report_recipient,
)
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.storage.sqlite import SQLiteRepository


@dataclass(frozen=True)
class SourceOnlyVerificationReport:
    observed: int
    employer_requests: int
    verified: int
    ciphertext: bytes | None = field(repr=False)


def _held():
    raise IndexJournalHeld('recurring source-only verification held')


def _preflight(scope, brief, client, recipient, authorize, clock):
    now = clock()
    if (type(scope) is not VerifiedStandingSourceOnlyScope or type(now) is not datetime
            or now.tzinfo is not UTC or not scope.run.original_hour <= scope.run.verified_at <= now < scope.expires_at
            or type(brief) is not SearchBrief or scope.region != 'us'
            or not source_only_local_environment()
            or scope.registry_snapshot.mode != 'core'
            or scope.registry_snapshot.approved_registry_sha256 != scope.approved_registry_sha256
            or provisioning_payload_sha256(brief.model_dump(mode='json')) != scope.stored_brief_sha256
            or _stable_brief_fingerprint(brief) != scope.stable_brief_sha256
            or type(recipient) is not str or hashlib.sha256(recipient.encode()).hexdigest() != scope.recipient_sha256
            or not _direct_client(client, client._transport) or authorize(scope) is not True):
        _held()
    validate_private_report_recipient(recipient, run_id=scope.run.run_id, attempt=1)
    return now


def run_recurring_source_only(*, scope, brief, journal_client, installation_token, provider_client,
                              account_key, checkpoint_key, employer_client, recipient, authorize, clock):
    """Common charged source and private verification, only for a trusted host.

    Preflight the independently authorized downstream sink BEFORE spending a
    source request. The producer still owns all shared quota accounting.
    """
    try:
        _preflight(scope, brief, employer_client, recipient, authorize, clock)
        if len({id(journal_client), id(provider_client), id(employer_client)}) != 3:
            _held()
        page = produce_recurring_page(scope, journal_client=journal_client, installation_token=installation_token,
            provider_client=provider_client, account_key=account_key, checkpoint_key=checkpoint_key,
            brief=brief, clock=clock)
        return verify_settled_source_only_page(page=page, scope=scope, brief=brief, client=employer_client,
            recipient=recipient, authorize=authorize, clock=clock)
    except Exception:  # noqa: BLE001 -- private source details never leave this boundary.
        _held()


def verify_settled_source_only_page(*, page, scope, brief, client, recipient, authorize, clock):
    """One allowed native core verification and private report under the same hour.

    No authorization is derived from a raw lead, an envelope, or a profile.
    No additional index request, remote database connection or Sheet write occurs.
    """
    try:
        now = _preflight(scope, brief, client, recipient, authorize, clock)
        if (type(page) is not RecurringDiscoveryPage or page._scope is not scope
                or page.result != 'complete_list_observation' or page.original_hour != scope.run.original_hour
                or len(page.leads) > scope.max_records or any(lead.region != scope.region for lead in page.leads)):
            _held()
        approved = scope.registry_snapshot.approved_companies()
        negatives = []
        selected = []
        holds = _core_negative_holds(page.leads)
        leads = tuple(lead for lead in page.leads if not lead.rejection_reason
                      and _authorized(lead, approved, None, brief) and not _core_held(lead, holds))
        page._claim.take()
        if not leads:
            return SourceOnlyVerificationReport(len(page.leads), 0, 0, None)

        def check_permission(request):
            if authorize(scope) is not True:
                raise httpx.RequestError('recurring source-only verification held', request=request)

        client.event_hooks['request'].append(check_permission)
        try:
            with TemporaryDirectory(prefix='jobsift-source-only-verify-') as tmp, _request_deadline(
                    client, clock, now, scope.expires_at, max_requests=5, reject_response_cookies=True) as physical:
                result = verify_and_route_leads(
                    leads, repository=SQLiteRepository(Path(tmp) / 'source.sqlite3'), brief=brief,
                    now=now, client=client, max_employer_requests=5, destination=Path(tmp) / 'private.csv',
                    idempotency_key='recurring-source-only', check_application_forms=True,
                    _capture_private_selected=selected.append, _capture_private_negative=negatives.append,
                    _capture_private_stale=negatives.append, _source_only_private_scope=scope,
                )
        finally:
            client.event_hooks['request'].remove(check_permission)
        at = clock()
        if type(at) is not datetime or at.tzinfo is not UTC or not now <= at < scope.expires_at or authorize(scope) is not True:
            _held()
        unknown = physical['cookie_held'] or any(
            job['verification_status'] in {'network_error', 'provider_error', 'malformed_response', 'rate_limited'}
            or job['verification_status'].startswith('form_http_') for job in result['jobs'])
        unknown = unknown or any(label not in {'visible_application_controls', 'form_closed_signal'}
                                 for label in result['application_proofs'].values())
        if unknown:
            return SourceOnlyVerificationReport(len(page.leads), physical['accepted'], 0, None)
        negatives.extend(_PrivateNegativeScope(candidate.provider, candidate.board, candidate.posting)
                         for candidate in selected if candidate.form_status == 'form_closed_signal')
        unique = {}
        for candidate in selected:
            if any(negative.matches(candidate) for negative in negatives):
                continue
            row = candidate.row('us')
            if row is not None and row.application_form_visible and row.disposition == 'employer_verified':
                unique.setdefault((row.provider, row.url), row)
        rows = tuple(unique.values())
        ciphertext = seal_private_link_report(recipient, rows, run_id=scope.run.run_id, attempt=1) if rows else None
        return SourceOnlyVerificationReport(len(page.leads), physical['accepted'], len(rows), ciphertext)
    except Exception:  # noqa: BLE001 -- never expose private provider or profile data.
        _held()
