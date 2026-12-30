"""Use one settled Headcount page with the existing scoped ATS preparation path.

The public fixture entry points reject real transports. The protected caller must establish
resource admission, current profile, approved employer registry and publication
grant before calling this function. Only opted-in grants may spend a bounded
board slice. No profile changes, release or Sheet writes. A provider without
an explicit matching scope remains held, regardless of what the index reports.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx

from job_scout.ashby_board_review import AshbyBoardReviewState
from job_scout.compact_core_proof import SOURCES as COMPACT_SOURCES
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    _headcount_freshness_hint_key,
    persist_admitted_verified_leads,
)
from job_scout.operator_clients import OperatorClientStore, provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint, known_ashby_withdrawal
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_discovery_preparation import (
    PublicationPreparationGrant,
    TeamtailorDiscoveryPreparation,
    registration_reads,
)

CORE = frozenset({'greenhouse','lever','smartrecruiters','workday'})


@dataclass(frozen=True)
class CorePageGrant:
    """Existing reservation ledger authority for an explicitly scoped core-only page.

    Only a trusted protected issuer may construct it. The fixture path below
    also independently rechecks the actual registered profile and destination.
    An optional provider grant is not required just to verify admitted core jobs.
    """
    client_id: str
    profile_id: str
    destination_id: str
    destination_sha256: str
    approved_registry_sha256: str
    expires_at: datetime
    max_requests: int
    reservation_id: str
    reservation_sha256: str


def _fixture_transport(repository, client):
    return (type(repository) is SQLiteRepository and not repository.remote_url
            and type(client) is httpx.Client and type(client._transport) is httpx.MockTransport
            and not client.trust_env and client.auth is None and not client.follow_redirects
            and not any(client.event_hooks.values()) and not any(client._mounts.values())
            and not client.cookies and not client.params
            and not any(name in client.headers for name in ('authorization','proxy-authorization','cookie')))


def _core_negative_holds(leads):
    """Conservatively retain exact negative identities across index record IDs."""
    negative = [lead for lead in leads if lead.source_platform in CORE and lead.rejection_reason]
    observed_postings = {(lead.source_platform,lead.provider_posting_id) for lead in negative if lead.provider_posting_id}
    for lead in negative:
        evidence = lead.source_posting_evidence
        raw = evidence.get('source_posting_id')
        if (evidence.get('source_platform') == lead.source_platform and isinstance(raw,str) and raw.strip()):
            observed_postings.add((lead.source_platform,raw.strip()))
    return ({lead.job_id for lead in negative}, observed_postings,
            {(lead.source_platform,lead.external_path) for lead in negative if lead.external_path})


def _core_held(lead, holds):
    jobs, postings, paths = holds
    return (lead.source_platform in CORE and (lead.job_id in jobs
            or (lead.source_platform,lead.provider_posting_id) in postings
            or (lead.source_platform,lead.external_path) in paths))


def recurring_profile_control_sha256(profile, destination_sha256):
    """The future standing issuer and receiver must bind the same current profile.

    This versioned witness includes active controls and destination binding. A
    previously approved paused profile witness is never recycled here.
    """
    return provisioning_payload_sha256({'version':'recurring-profile-controls-v1',
        'profile':profile.model_dump(mode='json'), 'destination_sha256':destination_sha256})


def _authorized(lead, approved, preparation, brief):
    p = lead.source_platform
    candidate = lead.ats_candidate
    if p in CORE:
        return (type(candidate) is dict and candidate.get('source') == p
                and candidate.get('target_identity') in approved)
    if preparation is None:
        return False
    if p == 'ashby':
        if type(candidate) is not dict or candidate.get('source') != p:
            negative = known_ashby_withdrawal(lead,brief)
            return bool(negative and f'ashby:{negative[0]}' in approved and preparation.includes(p,negative[0]))
        identity = candidate.get('target_identity')
        return (isinstance(identity,str) and identity.startswith('ashby:') and identity in approved
                and preparation.includes(p,identity.removeprefix('ashby:')))
    if p not in preparation.adapters:
        return False
    parser = preparation.adapters[p][0]
    coordinates = parser(lead.private_review_url) if parser is not None and lead.private_review_url else None
    return coordinates is not None and preparation.includes(p,coordinates[0])


def _bound_registry_matches(scope, approved_companies, mode):
    # Earlier disposable fixtures may supply only the digest; the standing
    # parser always provides the once-witnessed immutable map.
    snapshot = scope.registry_snapshot
    return snapshot is None or (type(snapshot) is RecurringRegistrySnapshot and snapshot.mode == mode
        and snapshot.approved_registry_sha256 == scope.approved_registry_sha256
        and snapshot.approved_companies() == approved_companies)


@contextmanager
def _request_deadline(client, clock, started_at, deadline, *, max_requests=None, reject_response_cookies=False):
    """Physical GET fence for both ordinary core and optional native requests."""
    last=started_at
    closed=False
    physical={'accepted':0,'cookie_held':False}

    def fence(request):
        nonlocal last, closed
        try:
            observed=clock()
            valid=(not closed and type(observed) is datetime and observed.tzinfo is UTC
                   and last<=observed<deadline and request.method=='GET'
                   and not any(name in request.headers for name in ('cookie','authorization','proxy-authorization'))
                   and (not reject_response_cookies or not client.cookies)
                   and (max_requests is None or physical['accepted']<max_requests))
        except Exception:  # noqa: BLE001 -- clock uncertainty permanently holds the invocation.
            valid=False
        if not valid:
            closed=True
            raise httpx.RequestError('recurring employer request held',request=request)
        last=observed
        physical['accepted']+=1

    def response_fence(response):
        nonlocal closed
        if 'set-cookie' in response.headers or client.cookies:
            physical['cookie_held']=True
            closed=True

    client.event_hooks['request'].append(fence)
    if reject_response_cookies:
        client.event_hooks['response'].append(response_fence)
    try:
        yield physical
    finally:
        client.event_hooks['request'].remove(fence)
        if reject_response_cookies:
            client.event_hooks['response'].remove(response_fence)
            # The initial fixture guard required an empty jar; never retain
            # employer response cookies or send a later authenticated request.
            client.cookies.clear()


def _mixed_profile_matches(preparation, scope):
    grant = preparation.grant
    from job_scout.teamtailor_discovery_preparation import registration_reads

    with registration_reads(preparation.repository) as reader:
        profile = ClientDeliveryProfileStore(reader).get(grant.client_id, grant.config.destination_id)
        destination = ClientSheetDestinationStore(reader).get(grant.client_id, grant.config.destination_id)
    return (profile.status == 'active'
        and grant.profile_id == delivery_profile_control_id(profile.client_id,profile.destination_id)
        and destination.status == 'ready' and destination.purpose == 'verified'
        and destination.config_sha256 == grant.destination_sha256
        and recurring_profile_control_sha256(profile,grant.destination_sha256) == scope.profile_control_sha256)


def route_precharged_page(page, scope, *, preparation, approved_companies, brief, client, now: datetime,
                          max_employer_requests: int, prepare_native: bool = False):
    """Offline entry point. It cannot authorize a hosted transport."""
    if type(preparation) is not TeamtailorDiscoveryPreparation or not _fixture_transport(preparation.repository, client):
        raise IndexJournalHeld('recurring verification held')
    return _route_native(page, scope, preparation=preparation, approved_companies=approved_companies,
                         brief=brief, client=client, now=now, max_employer_requests=max_employer_requests,
                         prepare_native=prepare_native)


def _prioritize_admitted_native_hints(eligible, preparation, now):
    """Rank only positive, exact admitted native slots. Index dates are hints only.

    Same coordinate uses its least-promising hint and keeps relative order.
    Preserve provider/board slots and any negative or malformed lead positions.
    """
    from job_scout.review_evidence import _exact_ashby_identity

    slots = {}
    priorities = {}
    for i, lead in enumerate(eligible):
        provider = lead.source_platform
        if provider not in preparation.adapters or lead.rejection_reason not in (None, 'unsupported_source'):
            continue
        try:
            if provider == 'ashby':
                identity = _exact_ashby_identity(lead)
                coords = (identity[0], str(identity[1])) if identity else None
            else:
                parser = preparation.adapters[provider][0]
                coords = parser(lead.private_review_url) if parser and lead.private_review_url else None
        except (TypeError, ValueError, KeyError):
            continue
        if (not coords or len(coords) != 2 or not all(type(part) is str and part for part in coords)
                or not preparation.includes(provider, coords[0])):
            continue
        identity = (provider, *coords)
        hint = _headcount_freshness_hint_key(lead, now)
        priorities[identity] = max(priorities.get(identity, hint), hint)
        slots.setdefault(identity[:2], []).append((i, identity, lead))
    ranked = list(eligible)
    for group in slots.values():
        ordered = sorted(group, key=lambda slot: priorities[slot[1]])
        for (i, _, _), (_, _, lead) in zip(group, ordered, strict=True):
            ranked[i] = lead
    return tuple(ranked)


def _route_native(page, scope, *, preparation, approved_companies, brief, client, now,
                  max_employer_requests, prepare_native, authorize_ashby_board=None):
    """Route authorized candidates through the unchanged shared ATS verifier once.

    ``approved_companies`` must come from the existing authenticated registry,
    never from the index response. The preparation grant is the existing
    managed-client native authority, including registered destination checks.
    This returns verification/preparation state for the existing caller; it
    can optionally prepare one native receipt in the same admitted invocation,
    without publishing or dispatching delivery. No provider is made eligible merely
    because its adapter is installed.
    """
    if (type(page) is not RecurringDiscoveryPage or type(scope) is not VerifiedStandingHeadcountScope
            or page._scope is not scope or page.result != 'complete_list_observation'
            or page.original_hour != scope.run.original_hour or type(now) is not datetime or now.tzinfo is not UTC
            or not page.original_hour <= scope.run.verified_at <= now < scope.expires_at
            or not now < page.original_hour + timedelta(hours=1) or scope.region != 'us'
            or len(page.leads) > scope.max_records or type(preparation) is not TeamtailorDiscoveryPreparation
            or type(prepare_native) is not bool
            or type(preparation.grant) is not PublicationPreparationGrant
            or preparation.private_fixture_active
            or not preparation.grant.reservation_id or not preparation.grant.reservation_sha256
            or not now < preparation.grant.expires_at <= min(scope.expires_at,page.original_hour+timedelta(hours=1))
            or not now <= preparation.clock() < preparation.grant.expires_at
            or preparation.page or preparation.spent != 0 or preparation.attempted_coordinates
            or preparation.board_attempted or preparation.prepared or preparation.prepared_counts
            or preparation.workable_widgets or preparation.board_throttled_providers
            or preparation.grant.client_id != brief.client_id
            or preparation.grant.brief_sha256 != scope.stored_brief_sha256
            or preparation.registration.brief_revision != scope.managed_revision
            or provisioning_payload_sha256(brief.model_dump(mode='json')) != scope.stored_brief_sha256
            or _stable_brief_fingerprint(brief) != scope.stable_brief_sha256
            or type(max_employer_requests) is not int or not 1 <= max_employer_requests <= preparation.grant.max_requests
            or type(approved_companies) is not dict
            or not _sha(scope.approved_registry_sha256,64)
            or provisioning_payload_sha256(approved_companies) != scope.approved_registry_sha256
            or not _bound_registry_matches(scope, approved_companies, 'mixed')
            or any(not isinstance(lead.region,str) or lead.region != scope.region for lead in page.leads)
            or not all(isinstance(k,str) and isinstance(v,str) for k,v in approved_companies.items())
            or not preparation.active(brief)):
        raise IndexJournalHeld('recurring verification held')
    grant = preparation.grant
    if not _mixed_profile_matches(preparation, scope):
        raise IndexJournalHeld('recurring verification held')
    # No fallback observers outside the explicitly granted native boards. For
    # a closed/contradictory sibling lacking exact scope, hold that entire index
    # identity rather than losing the negative evidence during scoping.
    admitted = [lead for lead in page.leads if _authorized(lead,approved_companies,preparation,brief)]
    authorized_ids = {lead.job_id for lead in admitted}
    unsupported_negative_ids = {lead.job_id for lead in page.leads if lead.job_id in authorized_ids
                                and lead.rejection_reason not in (None,'unsupported_source')
                                and not _authorized(lead,approved_companies,preparation,brief)}
    core_holds = _core_negative_holds(page.leads)
    eligible = tuple(lead for lead in admitted if lead.job_id not in unsupported_negative_ids and not _core_held(lead,core_holds))
    if prepare_native:
        # A native preparation grant does not authorize the compact form path.
        # Writing these to inventory now would make a later compact grant
        # reject its own candidate as an existing full-body observation.
        eligible = tuple(lead for lead in eligible if lead.source_platform not in COMPACT_SOURCES)
        # Spend the existing indexed budget on candidates capable of preparing
        # a receipt before ordinary inventory-only detail checks. Preserve the
        # scope/negative filters; only rank exact positive same-board native slots.
        eligible = tuple(sorted(eligible, key=lambda lead: lead.source_platform not in preparation.providers))
        eligible = _prioritize_admitted_native_hints(eligible, preparation, now)
    page._claim.take()
    if not SourceDiscoveryStore(preparation.repository).claim_publication_grant(
            grant_id=grant.reservation_id, policy_sha256=grant.reservation_sha256,
            expires_at=grant.expires_at, max_requests=grant.max_requests, now=now):
        raise IndexJournalHeld('recurring verification held')
    if preparation._employer_access is not None:
        preparation._employer_access.confirm_claim(scope, grant, client)
    # Preserve the existing optional board slice within the physical employer
    # cap. A verification-only request never starts a new board search.
    board_reserve = (
        min(max_employer_requests, preparation.board_budget)
        if prepare_native and grant.board_discovery_enabled is True and max_employer_requests >= 3 else 0
    )
    # An Ashby index observation (including an unselected or closed sibling)
    # precludes this independent fallback. Never manufacture an index record.
    ashby_target = None
    if (prepare_native and not admitted and callable(authorize_ashby_board)
            and grant.board_discovery_enabled is True and max_employer_requests >= 5
            and not preparation.private_scope_active
            and scope.registry_snapshot is not None and len(grant.provider_boards) == 1
            and grant.provider_boards[0][0] == "ashby" and len(grant.provider_boards[0][1]) == 1
            and [count for name, count in page.present if name == "ashby"] == [0]
            and all(lead.source_platform != "ashby" for lead in page.leads)):
        board, = grant.provider_boards[0][1]
        employer = approved_companies.get(f"ashby:{board}")
        if employer and employer.strip():
            ashby_target = board, employer
    if not eligible and not board_reserve and ashby_target is None:
        return {'verified_jobs':0, 'employer_requests_sent':0, 'scope_held':len(page.leads)}
    indexed_budget = max_employer_requests - board_reserve
    throttled = set()
    with _request_deadline(client,preparation.clock,now,min(scope.expires_at,grant.expires_at),
                           max_requests=max_employer_requests) as physical:
        result = persist_admitted_verified_leads(
            eligible, repository=preparation.repository, brief=brief, now=now, client=client,
            approved_companies=approved_companies, seen_postings=set(),
            direct_verification_state=DirectVerificationRunState(), private_review_throttled_sources=throttled,
            deferred_review_store=preparation.store, ashby_review_state=AshbyBoardReviewState(),
            ashby_remaining_requests=indexed_budget, core_remaining_requests=indexed_budget,
            track_retry_leads=True, teamtailor_preparation=preparation,
        )
        if ashby_target is not None:
            if physical["accepted"] or result["employer_requests_sent"]:
                raise IndexJournalHeld("recurring verification held")
            verified = _ashby_board_fallback(
                preparation, scope, brief, client, ashby_target, authorize_ashby_board,
            )
            if physical["accepted"] != preparation.spent or preparation.spent > 2:
                raise IndexJournalHeld("recurring verification held")
            result.update(board_publication_requests=preparation.spent,
                          board_publication_verified=verified, employer_requests_sent=preparation.spent)
            result["verified_jobs"] += verified
            result["persisted_jobs"] += verified
        elif board_reserve:
            from job_scout.headcountlabs import _lead_resume_key

            # Match discovery's board exclusions across the *whole* page. A
            # filtered sibling must not erase a known closure or contradiction.
            def soft_hint(lead):
                evidence = lead.source_posting_evidence
                check = evidence.get("latest_application_check")
                return (
                    lead.rejection_reason in {"wrong_region", "role_miss", "wrong_work_mode", "stale_index_record"}
                    and bool(lead.job_id) and lead.job_id not in unsupported_negative_ids
                    and evidence.get("posting_status") == "listed"
                    and evidence.get("known_index_contradiction") in (None, False)
                    and (check is None or isinstance(check, dict)
                         and check.get("result") in ("available", "unknown", "unchecked"))
                )

            hard_ids = {(lead.source_platform, lead.job_id) for lead in page.leads if not soft_hint(lead)}
            indexed_keys = {}
            excluded = set()
            denied = {
                lead.job_id for lead in page.leads
                if lead.rejection_reason not in (None, "unsupported_source")
            }
            blocked = set()
            for lead in page.leads:
                provider = lead.source_platform
                if provider not in preparation.board_providers or provider not in preparation.adapters:
                    continue
                coordinates = preparation.adapters[provider][0](lead.private_review_url)
                if coordinates is None:
                    continue
                coordinate = (provider, *coordinates)
                indexed_keys.setdefault(coordinate, set()).add(_lead_resume_key(lead))
                if (provider, lead.job_id) in hard_ids:
                    excluded.add(coordinate)
                if lead.job_id in denied:
                    # A deferred Review write can mark every lead for retry,
                    # including an explicit negative. Never resume those here.
                    blocked.add(coordinate)
            retry = set(result.get("_retry_lead_keys", ()))
            resume = {
                coordinate: next(iter(keys)) for coordinate, keys in indexed_keys.items()
                if len(keys) == 1 and keys <= retry and coordinate not in preparation.attempted_coordinates
                and coordinate not in blocked
            }
            if (physical["accepted"] != result["employer_requests_sent"] or physical["accepted"] > indexed_budget
                    or not _mixed_profile_matches(preparation, scope)):
                raise IndexJournalHeld('recurring verification held')
            used, verified = preparation.collect_board(
                brief, client=client, remaining_requests=board_reserve, held_providers=throttled,
                excluded=(excluded - resume.keys()) | preparation.attempted_coordinates, resume_keys=resume,
            )
            result["employer_requests_sent"] += used
            if physical["accepted"] != result["employer_requests_sent"]:
                raise IndexJournalHeld('recurring verification held')
            result["board_publication_requests"] = used
            result["board_publication_verified"] = verified
            result["verified_jobs"] += verified
            result["persisted_jobs"] += verified
    # Reuse the same-run proof objects from both routes in one prepared receipt.
    if prepare_native:
        if (not now <= preparation.clock() < min(scope.expires_at, grant.expires_at)
                or not _mixed_profile_matches(preparation, scope) or not preparation.active(brief)):
            raise IndexJournalHeld('recurring verification held')
        if ashby_target is not None and preparation.page and authorize_ashby_board() is not True:
            raise IndexJournalHeld("recurring verification held")
        completed, selected = preparation.prepare_page(brief)
        retry = set(result.get('_retry_lead_keys', ()))
        result['_retry_lead_keys'] = sorted(retry - completed)
        result['retry_required'] = max(0, result.get('retry_required', 0) - len(retry & completed))
        result['native_prepared'] = selected
        if selected:
            for provider, count in preparation.prepared_counts.items():
                result[f'{provider}_publication_prepared'] = count
    return {**result,'scope_held':len(page.leads)-len(eligible)}


def _ashby_board_fallback(preparation, scope, brief, client, target, authorize):
    """Reuse one Ashby capture and one form under the claimed native grant."""
    def current():
        if (not preparation.active(brief) or not _mixed_profile_matches(preparation, scope)
                or authorize() is not True or preparation.clock() >= preparation.grant.expires_at):
            raise IndexJournalHeld("recurring verification held")

    return _run_bound_ashby_board(preparation, brief, client, target, current)


def _run_bound_ashby_board(preparation, brief, client, target, current):
    """Shared native operation; only a caller's existing admission may authorize I/O."""
    from job_scout.ashby_board_review import (
        select_board_candidate,
        stage_verified_ashby_publication,
        verify_board_candidate,
    )
    from job_scout.matching.matcher import match_job
    from job_scout.scoped_provider_requests import public_stateless_cookies, scoped_job_get_urls

    board, employer = target
    state = AshbyBoardReviewState()
    repository = preparation.repository
    destination = f"client-sheet://{preparation.grant.config.destination_id}"
    preparation.board_attempted = True
    expected = scoped_job_get_urls("ashby", (board, ""), None)[0]

    def fence(request):
        nonlocal expected
        if expected is None or str(request.url) != expected or preparation.spent >= 2:
            raise IndexJournalHeld("recurring verification held")
        current()
        expected = None
        preparation.spent += 1

    def respect_throttle(response):
        if response.status_code in (403, 429) or "retry-after" in response.headers:
            state.throttled = True

    client.event_hooks["request"].append(fence)
    client.event_hooks["response"].append(respect_throttle)
    try:
        with public_stateless_cookies(client):
            capture, used = state.capture(board, client, preparation.clock(), 1)
            if state.throttled or capture.status != "observed" or used != 1:
                return 0
            current()
            candidate = select_board_candidate(
                state=state, board=board, employer=employer, brief=brief, now=preparation.clock(),
                client=client, repository=repository, destination=destination,
            )
            if candidate is None:
                return 0
            job, binding = candidate
            expected = scoped_job_get_urls("ashby", (board, job.source_job_id), None)[1]
            if str(job.apply_url) != expected:
                return 0
            status, _, requests, verified, proof = verify_board_candidate(
                job, binding, state=state, now=preparation.clock(), client=client,
                repository=repository, remaining_requests=1,
            )
            if (state.throttled or status != "employer_publication_verified" or requests != 1 or proof is None
                    or verified is None or verified.id != job.id or preparation.spent != 2):
                return 0
    finally:
        client.event_hooks["response"].remove(respect_throttle)
        client.event_hooks["request"].remove(fence)
    current()
    if (repository.is_historically_surfaced(verified, brief.client_id, destination)
            or not stage_verified_ashby_publication(
                repository, verified, match_job(verified, brief), proof, state, preparation.clock(),
            )):
        return 0
    preparation.page[f"direct-board:ashby:{board}:{verified.source_job_id}"] = verified, proof
    return 1


def _core_current_matches(repository, grant, scope, now):
    with registration_reads(repository) as reader:
        return _current_controls(reader, grant, scope, now)


def _current_controls(repository, grant, scope, now):
    profile_store=ClientDeliveryProfileStore(repository)
    profile=profile_store.get(grant.client_id,grant.destination_id)
    managed=OperatorClientStore(repository).get_for_profile(grant.client_id,grant.destination_id)
    destination=ClientSheetDestinationStore(repository).get(grant.client_id,grant.destination_id)
    return (profile.status=='active' and profile.delivery_mode=='review'
            and grant.profile_id==delivery_profile_control_id(profile.client_id,profile.destination_id)
            and destination.status=='ready' and destination.purpose=='verified'
            and destination.config_sha256==grant.destination_sha256
            and managed is not None and managed.brief_revision==scope.managed_revision
            and managed.sourcing_plan_id==profile.sourcing_plan_id
            and managed.brief_sha256==scope.stored_brief_sha256
            and _stable_brief_fingerprint(managed.brief)==scope.stable_brief_sha256
            and recurring_profile_control_sha256(profile,grant.destination_sha256)==scope.profile_control_sha256
            and profile_store.remaining_today(profile,now=now)>0)


def _prepare_core_receipt(page, scope, eligible, *, repository, grant, approved_companies,
                          brief, client, now, clock, destination, physical, on_prepared):
    """Same-process verification: one exact native detail/form, existing compact receipt.

    A genuine ephemeral v1 envelope commits to the observed evidence. It is
    never asserted to be an independent external artifact or an issuer, never
    uploaded, and never used to reconstruct the complete Job. The prior page,
    scope and one durable grant claim are required for this invocation.
    """
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    from job_scout.application_proof import probe_application
    from job_scout.headcountlabs_verify import (
        _capture_delivery_evidence,
        _prioritize_admitted_core_hints,
        _private_form_capable_leads,
        _PrivateObservedForm,
        verify_single_posting,
    )
    from job_scout.mandatory_only_match import mandatory_only_match
    from job_scout.matching.matcher import match_job
    from job_scout.private_delivery_evidence import (
        open_private_delivery_evidence,
        seal_private_delivery_evidence,
    )
    from job_scout.private_delivery_receiver import (
        PrivateDeliveryFixtureScope,
        _profile,
        _receipt_check,
        _receipt_scope_check,
        _stage_compact_prepared_receipt,
        fixture_scope_sha256,
    )
    from job_scout.private_link_report import recipient_public_key

    form_cap=min(2,grant.max_requests-1)
    detail_cap=grant.max_requests-form_cap
    forms=0
    details=0
    eligible=_prioritize_admitted_core_hints(_private_form_capable_leads(eligible),now,approved_companies)
    for lead in eligible:
        if details>=detail_cap or forms>=form_cap or physical['accepted']>=grant.max_requests:
            break
        if details and not _core_current_matches(repository,grant,scope,clock()):
            raise IndexJournalHeld('recurring compact preparation held')
        identity=lead.ats_candidate['target_identity']
        before=physical['accepted']
        result=verify_single_posting(replace(lead,employer_name=approved_companies[identity]),client=client,now=now)
        actual=physical['accepted']-before
        if actual!=result.employer_requests or actual>1:
            raise IndexJournalHeld('recurring compact preparation held')
        details+=actual
        if physical['cookie_held'] or result.verification_status in ('network_error','rate_limited','provider_error','malformed_response'):
            break
        job=result.job
        detail_at=clock()
        if (job is None or result.verification_status!='verified' or actual!=1
                or result.freshness_status!='fresh_72h' or not job.description_text
                or job.remote_status.value!='remote' or 'United States' not in job.eligible_countries):
            continue
        match=match_job(job,brief)
        if match.decision.value!='strong_match' and not mandatory_only_match(brief,match):
            continue
        if not _core_current_matches(repository,grant,scope,clock()):
            raise IndexJournalHeld('recurring compact preparation held')
        # Skip known history before spending a form slot. The compact stage
        # still rechecks identity and dedupe under the writer lock.
        with repository.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM jobs WHERE id=? OR (source=? AND source_board_id=? AND source_job_id=?)",
                (job.id, job.source, job.source_board_id, job.source_job_id),
            ).fetchone() or repository._is_historically_surfaced(
                connection, job, grant.client_id, destination.logical_uri,
            ):
                continue
        before=physical['accepted']
        form=probe_application(job,client,remaining_requests=min(form_cap-forms,grant.max_requests-before),
                               retain_observed_form_url=True)
        actual=physical['accepted']-before
        if actual!=form.requests or actual>form_cap-forms:
            raise IndexJournalHeld('recurring compact preparation held')
        forms+=actual
        if physical['cookie_held']:
            break
        if form.status=='form_closed_signal' and actual:
            continue  # Only a definitive closure can use the remaining distinct slot.
        captured=_PrivateObservedForm.capture(job,form)
        if captured is None or not actual:
            break
        evidence=_capture_delivery_evidence(job=job,match=match,brief=brief,record_id=lead.job_id,
            detail_observed_at=detail_at,form=captured,_managed_mandatory_only_fixture=True)
        if evidence is None:
            raise IndexJournalHeld('recurring compact preparation held')
        recipient=X25519PrivateKey.generate()
        envelope=seal_private_delivery_evidence(recipient_public_key(recipient),evidence,
            run_id=scope.run.run_id,attempt=1,head_sha=scope.run.head)
        decoded=open_private_delivery_evidence(recipient,envelope,run_id=scope.run.run_id,attempt=1,head_sha=scope.run.head)
        if decoded!=evidence:
            raise IndexJournalHeld('recurring compact preparation held')
        expiry=min(scope.expires_at,grant.expires_at,page.original_hour+timedelta(hours=1))
        receipt_scope=PrivateDeliveryFixtureScope(
            scope.run.run_id,1,scope.run.head,sha256(envelope).hexdigest(),grant.reservation_id,expiry.isoformat(),1+actual,
            grant.client_id,grant.profile_id,grant.destination_id,grant.destination_sha256,destination.spreadsheet_id,
            destination.sheet_id,scope.stable_brief_sha256,job.source,job.source_board_id,job.company,True,
            scope.managed_revision,scope.stored_brief_sha256,
        )
        observed=clock()
        _receipt_scope_check(receipt_scope,fixture_scope_sha256(receipt_scope),envelope,brief,observed)
        _receipt_check(decoded,receipt_scope,brief,observed)
        profile,_=_profile(repository,receipt_scope)
        if (physical['cookie_held'] or client.cookies
                or recurring_profile_control_sha256(profile,grant.destination_sha256)!=scope.profile_control_sha256
                or not _core_current_matches(repository,grant,scope,observed)):
            raise IndexJournalHeld('recurring compact preparation held')
        prepared=_stage_compact_prepared_receipt(repository=repository,job=job,match=match,brief=brief,
            scope=receipt_scope,expiry=expiry,form=form,now=now,detail_observed_at=detail_at,
            form_observed_at=captured.observed_at,source_record_id=lead.job_id)
        if prepared.status!='prepared' or prepared.selected_count!=1:
            raise IndexJournalHeld('recurring compact preparation held')
        if on_prepared is not None:
            on_prepared(prepared)
        return {'verified_jobs':1,'employer_requests_sent':physical['accepted'],'core_prepared':1}
    return {'verified_jobs':0,'employer_requests_sent':physical['accepted'],'core_prepared':0}


def route_precharged_core_page(page, scope, *, repository, grant, approved_companies, brief, client, now, clock, prepare_core: bool = False):
    """Offline entry point. It cannot authorize a hosted transport."""
    if not _fixture_transport(repository, client):
        raise IndexJournalHeld('recurring verification held')
    return _route_core(page, scope, repository=repository, grant=grant, approved_companies=approved_companies,
                       brief=brief, client=client, now=now, clock=clock, prepare_core=prepare_core, on_prepared=None)


def _route_core(page, scope, *, repository, grant, approved_companies, brief, client, now, clock,
                prepare_core, on_prepared):
    """Use precisely the common core verifier when no native grant exists.

    This is the complementary choice for the same produced page, not a second
    pass after the mixed route. It uses the same durable reservation table and
    page claim. An independently approved exact registry is mandatory; a core
    ATS name or an index-supplied company is never sufficient. No delivery.
    """
    if (type(page) is not RecurringDiscoveryPage or type(scope) is not VerifiedStandingHeadcountScope
            or page._scope is not scope or page.result != 'complete_list_observation'
            or page.original_hour != scope.run.original_hour or type(now) is not datetime or now.tzinfo is not UTC
            or not page.original_hour <= scope.run.verified_at <= now < scope.expires_at
            or not now < page.original_hour + timedelta(hours=1) or scope.region != 'us'
            or len(page.leads)>scope.max_records or type(grant) is not CorePageGrant
            or type(prepare_core) is not bool
            or grant.client_id != brief.client_id
            or not now < grant.expires_at <= min(scope.expires_at,page.original_hour+timedelta(hours=1))
            or not callable(clock) or not now<=clock()<grant.expires_at
            or type(grant.max_requests) is not int or not 2 <= grant.max_requests <= 15
            or (prepare_core and grant.max_requests>5)
            or not _sha(grant.reservation_sha256,64) or not _sha(grant.destination_sha256,64)
            or type(approved_companies) is not dict or not approved_companies
            or any(not isinstance(k,str) or not isinstance(v,str) or k.split(':',1)[0] not in CORE
                   or ':' not in k for k,v in approved_companies.items())
            or provisioning_payload_sha256(approved_companies) != grant.approved_registry_sha256
            or grant.approved_registry_sha256 != scope.approved_registry_sha256
            or not _bound_registry_matches(scope, approved_companies, 'core')
            or provisioning_payload_sha256(brief.model_dump(mode='json')) != scope.stored_brief_sha256
            or _stable_brief_fingerprint(brief) != scope.stable_brief_sha256
            or any(lead.region != scope.region for lead in page.leads)):
        raise IndexJournalHeld('recurring verification held')
    profile_store = ClientDeliveryProfileStore(repository)
    profile = profile_store.get(grant.client_id,grant.destination_id)
    managed = OperatorClientStore(repository).get_for_profile(grant.client_id,grant.destination_id)
    destination = ClientSheetDestinationStore(repository).get(grant.client_id,grant.destination_id)
    if (profile.status != 'active' or (prepare_core and profile.delivery_mode!='review') or grant.profile_id != delivery_profile_control_id(profile.client_id,profile.destination_id)
            or destination.status != 'ready' or destination.purpose != 'verified'
            or destination.config_sha256 != grant.destination_sha256
            or managed is None or managed.brief_revision != scope.managed_revision
            or managed.sourcing_plan_id != profile.sourcing_plan_id
            or managed.brief_sha256 != scope.stored_brief_sha256
            or _stable_brief_fingerprint(managed.brief) != scope.stable_brief_sha256
            or recurring_profile_control_sha256(profile,grant.destination_sha256) != scope.profile_control_sha256
            or profile_store.remaining_today(profile,now=now) <= 0):
        raise IndexJournalHeld('recurring verification held')
    _require_clear_destination(repository, grant.client_id, grant.destination_id)
    holds = _core_negative_holds(page.leads)
    eligible = tuple(lead for lead in page.leads if not lead.rejection_reason
                     and _authorized(lead,approved_companies,None,brief) and not _core_held(lead,holds))
    page._claim.take()
    if not SourceDiscoveryStore(repository).claim_publication_grant(
            grant_id=grant.reservation_id,policy_sha256=grant.reservation_sha256,
            expires_at=grant.expires_at,max_requests=grant.max_requests,now=now):
        raise IndexJournalHeld('recurring verification held')
    if not eligible:
        return {'verified_jobs':0,'employer_requests_sent':0,'scope_held':len(page.leads)}
    with _request_deadline(client,clock,now,grant.expires_at,max_requests=grant.max_requests,
                           reject_response_cookies=prepare_core) as physical:
        if prepare_core:
            result=_prepare_core_receipt(page,scope,eligible,repository=repository,grant=grant,
                approved_companies=approved_companies,brief=brief,client=client,now=now,clock=clock,
                destination=destination,physical=physical,on_prepared=on_prepared)
            return {**result,'scope_held':len(page.leads)-len(eligible)}
        result = persist_admitted_verified_leads(
            eligible,repository=repository,brief=brief,now=now,client=client,
            approved_companies=approved_companies,seen_postings=set(),
            direct_verification_state=DirectVerificationRunState(),
            core_remaining_requests=grant.max_requests,track_retry_leads=True,
        )
    return {**result,'scope_held':len(page.leads)-len(eligible)}


def _require_clear_destination(repository, client_id, destination_id):
    # Hold unresolved prepared/possibly appended batches, following the managed
    # native path; never mutate or reconcile here.
    with repository.connect() as connection:
        unresolved = connection.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
            "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
            (client_id,f'client-sheet://{destination_id}'),
        ).fetchone()
    if unresolved is not None:
        raise IndexJournalHeld('recurring verification held')
