"""Verify the actual settled keyless page through existing employer detail and form paths.

No hosted permission issuer, delivery, storage or provider search is created
here. The protected caller must bind separate source and employer authority,
the exact current registry/brief, and a shared physical request/identity claim.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.application_proof import ApplicationProof, probe_application
from job_scout.domain.models import Job, JobMatch, MatchDecision, RemoteStatus, SearchBrief
from job_scout.europe_brief_policy import approved_europe_brief
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    freshness_status,
    observe_exact_core_posting,
)
from job_scout.free_job_indexes import FREE_INDEX_SPECS, FreeIndexLead, _classify_official_url
from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_precharged_verification import _request_deadline
from job_scout.headcount_recurring_registry import validate_recurring_registry_snapshot
from job_scout.headcount_recurring_source import source_only_local_environment
from job_scout.keyless_hourly_session import KeylessHourlySession, SourceQualifiedDiscoveryPage
from job_scout.mandatory_only_match import mandatory_only_match
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.pegel_private_report import _credit_url
from job_scout.private_link_report import private_report_url_allowed
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha
from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
from job_scout.workable_private_review import _region_scope


@dataclass(frozen=True, repr=False)
class KeylessEmployerScope:
    source_grant_sha256: str
    registry_sha256: str
    brief_sha256: str
    stable_brief_sha256: str
    issued_at: datetime
    expires_at: datetime
    max_employer_requests: int


@dataclass(frozen=True, repr=False)
class KeylessVerifiedLink:
    source: str
    region: str
    provider: str
    url: str
    attribution: str
    attribution_url: str


@dataclass(frozen=True, repr=False)
class KeylessNativeObservation:
    """Private same-run employer evidence, not a delivery grant or stored row."""

    source: str
    source_record_id: str
    attribution: str
    attribution_url: str
    job: Job
    match: JobMatch
    form: ApplicationProof
    detail_observed_at: datetime
    form_observed_at: datetime


@dataclass(frozen=True)
class KeylessVerificationResult:
    observed: int
    employer_requests: int
    verified: int
    # Only a trusted caller may retain these privately and preserve attribution.
    rows: tuple[KeylessVerifiedLink, ...] = field(repr=False)
    # The eventual shared writer must receive these original observations,
    # not reconstruct native Jobs from public-link projections.
    observations: tuple[KeylessNativeObservation, ...] = field(default=(), repr=False)


def _held():
    raise IndexJournalHeld('keyless employer verification held')


def _preflight(session,scope,brief,registry,client,authorize,clock,transport):
    now=clock()
    if (type(session) is not KeylessHourlySession or type(scope) is not KeylessEmployerScope
            or type(now) is not datetime or now.tzinfo is not UTC
            or type(scope.issued_at) is not datetime or scope.issued_at.tzinfo is not UTC
            or type(scope.expires_at) is not datetime or scope.expires_at.tzinfo is not UTC
            or not scope.issued_at<=now<scope.expires_at<=session.grant.expires_at
            or now-scope.issued_at>timedelta(minutes=30)
            or not _sha(scope.source_grant_sha256,64) or scope.source_grant_sha256!=session.grant.grant_sha256
            or type(brief) is not SearchBrief or not _sha(scope.brief_sha256,64)
            or provisioning_payload_sha256(brief.model_dump(mode='json'))!=scope.brief_sha256
            or _stable_brief_fingerprint(brief)!=scope.stable_brief_sha256
            or type(scope.max_employer_requests) is not int or not 1<=scope.max_employer_requests<=MAX_RUN_REQUESTS
            or client is session.client or not _direct_client(client,transport)
            or not source_only_local_environment()):
        _held()
    snapshot=validate_recurring_registry_snapshot(registry,expected_registry_sha256=scope.registry_sha256,
        now=now,issued_at=scope.issued_at)
    region=_region_scope(brief)
    if (snapshot.mode!='core' or region is None
            or (session.grant.region=='us' and region[0]!='us')
            or (session.grant.region=='europe' and (region[0]!='eu' or not approved_europe_brief(brief)))
            or authorize(session,scope,brief,snapshot,None) is not True):
        _held()
    finished=clock()
    if (type(finished) is not datetime or finished.tzinfo is not UTC or not now<=finished<scope.expires_at
            or not _direct_client(client,transport) or not source_only_local_environment()):
        _held()
    return finished


def fetch_and_verify_keyless(*,session,scope,brief,registry,client,authorize,
                             claim_posting,reserve_request,clock):
    """Preflight downstream before the source GET; then verify one settled page.

    claim_posting and reserve_request must be shared by all sources in the
    protected hour. No caller may substitute an unverified index label.
    """
    try:
        transport=client._transport
        _preflight(session,scope,brief,registry,client,authorize,clock,transport)
        if not callable(claim_posting) or not callable(reserve_request):
            _held()
        page=session.fetch()
        now=_preflight(session,scope,brief,registry,client,authorize,clock,transport)
        if (type(page) is not SourceQualifiedDiscoveryPage or page.source!=session.grant.source.value
                or page.region!=session.grant.region or type(page.raw_records) is not int
                or not 0<=page.raw_records<=session.permit.max_records or page.raw_records!=len(page.leads)
                or not _sha(page.checkpoint_sha,40) or page.checkpoint_sha==session.charge.checkpoint_head
                or authorize(session,scope,brief,registry,page) is not True):
            _held()
        checked=clock()
        if (type(checked) is not datetime or checked.tzinfo is not UTC or not now<=checked<scope.expires_at
                or not _direct_client(client,transport) or not source_only_local_environment()):
            _held()
        now=checked
        session.claim_verification(page)
        approved=registry.approved_companies()
        expected_hooks=None
        selected={}
        native_observations={}
        # Explicit conflicting source records cannot promote the same exact
        # coordinate, regardless of ordering or whichever row is selected.
        negatives=set()
        for candidate_lead in page.leads:
            if (type(candidate_lead) is FreeIndexLead and candidate_lead.status!='ready_for_verification'
                    and type(candidate_lead.ats_candidate) is dict and candidate_lead.provider_posting_id):
                c=candidate_lead.ats_candidate
                negatives.add((c.get('source'),c.get('target_identity'),candidate_lead.provider_posting_id))
        spec=FREE_INDEX_SPECS[page.source]
        failed=False
        def rate_fence(response):
            nonlocal failed
            # A parseable 200 carrying an explicit throttling signal is not
            # usable evidence. Hold the whole page before further requests.
            if response.status_code==429 or 'retry-after' in response.headers:
                failed=True
                raise httpx.RequestError('keyless employer rate held',request=response.request)
        def gate(request):
            before=clock()
            exact_url, method=request.url,request.method
            admitted=(authorize(session,scope,brief,registry,page) is True
                    and reserve_request(session,scope,page,request) is True)
            after=clock()
            if (not admitted or type(before) is not datetime or before.tzinfo is not UTC
                    or type(after) is not datetime or after.tzinfo is not UTC
                    or not now<=before<=after<scope.expires_at
                    or exact_url!=request.url or method!='GET' or request.method!=method
                    or any(name in request.headers for name in ('cookie','authorization','proxy-authorization'))
                    or not _direct_client(client,transport,request_hooks=expected_hooks[0],response_hooks=expected_hooks[1])
                    or not source_only_local_environment()):
                raise httpx.RequestError('keyless employer request held',request=request)
        with _request_deadline(client,clock,now,scope.expires_at,max_requests=scope.max_employer_requests,
                               reject_response_cookies=True) as physical:
            client.event_hooks['request'].append(gate)
            client.event_hooks['response'].append(rate_fence)
            expected_hooks=(tuple(client.event_hooks['request']),tuple(client.event_hooks['response']))
            try:
                for lead in page.leads:
                    if scope.max_employer_requests-physical['accepted']<2:
                        break
                    if (type(lead) is not FreeIndexLead or lead.origin_source!=page.source or lead.region!=page.region
                            or lead.status!='ready_for_verification' or not lead.record_id or lead.record_id=='missing'
                            or type(lead.discovery_evidence) is not dict
                            or lead.discovery_evidence.get('index_source')!=page.source
                            or lead.discovery_evidence.get('authoritative_publication_date') is not False
                            or lead.attribution_text!=spec.attribution_text
                            or (page.source=='yubhub' and lead.attribution_url!=spec.attribution_url)
                            or (page.source=='pegel' and (not _credit_url(lead.attribution_url)
                                or lead.attribution_url!=lead.intermediary_url
                                or lead.discovery_evidence.get('attribution_url')!=lead.attribution_url))):
                        continue
                    url,candidate,posting,external,status=_classify_official_url(lead.official_url)
                    if (status!='ready_for_verification' or candidate is None or url!=lead.official_url
                            or candidate!=lead.ats_candidate or posting!=lead.provider_posting_id
                            or external!=lead.external_path or candidate['source'] not in {'lever','smartrecruiters'}
                            or candidate['target_identity'] not in approved):
                        continue
                    identity=(candidate['source'],candidate['target_identity'],posting)
                    if identity in negatives or identity in selected or claim_posting(session,scope,page,identity) is not True:
                        continue
                    observed=observe_exact_core_posting(ExactPostingRequest(candidate,approved[candidate['target_identity']],
                        posting,external),origin=DiscoveryOrigin(page.source,lead.record_id,lead.discovery_evidence),
                        client=client,now=now)
                    if observed.status=='closed_at_employer':
                        continue
                    if observed.status!='verified' or observed.job is None:
                        failed=True
                        break
                    detail_seen=clock()
                    if type(detail_seen) is not datetime or detail_seen.tzinfo is not UTC or not now<=detail_seen<scope.expires_at:
                        failed=True
                        break
                    if observed.freshness_status!='fresh_72h':
                        continue
                    job=observed.job
                    if (job.remote_status is not RemoteStatus.REMOTE
                            or not (job.eligible_countries & set(brief.target_market.countries))):
                        continue
                    match=match_job(job,brief)
                    matched_at=clock()
                    if type(matched_at) is not datetime or matched_at.tzinfo is not UTC or not detail_seen<=matched_at<scope.expires_at:
                        failed=True
                        break
                    match=match.model_copy(update={"evaluated_at":matched_at})
                    if match.decision is not MatchDecision.STRONG_MATCH and not mandatory_only_match(brief,match):
                        continue
                    proof=probe_application(job,client,remaining_requests=scope.max_employer_requests-physical['accepted'],
                        retain_observed_form_url=True)
                    if proof.status=='form_closed_signal':
                        continue
                    if (proof.status!='visible_application_controls' or proof.form_url is None
                            or not private_report_url_allowed(job.source,proof.form_url)):
                        failed=True
                        break
                    form_seen=clock()
                    if (type(form_seen) is not datetime or form_seen.tzinfo is not UTC or not matched_at<=form_seen<scope.expires_at):
                        failed=True
                        break
                    if freshness_status(job,now=form_seen)!='fresh_72h':
                        continue
                    selected[identity]=KeylessVerifiedLink(page.source,page.region,job.source,proof.form_url,
                        spec.attribution_text,lead.attribution_url)
                    attributed_job=job.model_copy(deep=True)
                    attributed_job.raw_metadata={
                        **job.raw_metadata,
                        "free_index_discovery":{
                            "index_source":page.source,"index_record_id":lead.record_id,
                            "license":spec.license_id,"attribution":spec.attribution_text,
                            "attribution_url":lead.attribution_url,
                            "authoritative_publication_date":False,
                        },
                    }
                    native_observations[identity]=KeylessNativeObservation(
                        page.source,lead.record_id,spec.attribution_text,lead.attribution_url,
                        attributed_job,match.model_copy(deep=True),proof,detail_seen,form_seen,
                    )
            finally:
                client.event_hooks['request'].remove(gate)
                client.event_hooks['response'].remove(rate_fence)
        finished=clock()
        if (type(finished) is not datetime or finished.tzinfo is not UTC or not now<=finished<scope.expires_at
                or authorize(session,scope,brief,registry,page) is not True):
            _held()
        final_clock=clock()
        if (type(final_clock) is not datetime or final_clock.tzinfo is not UTC
                or not finished<=final_clock<scope.expires_at or not _direct_client(client,transport)
                or not source_only_local_environment()):
            _held()
        held=failed or physical['cookie_held']
        rows=() if held else tuple(selected.values())
        observations=() if held else tuple(native_observations.values())
        return KeylessVerificationResult(page.raw_records,physical['accepted'],len(rows),rows,observations)
    except Exception:  # noqa: BLE001 -- no private result or raw provider error escapes.
        _held()
