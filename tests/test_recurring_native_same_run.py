"""One precharged page -> same native proof -> existing prepared receipt, offline."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_headcountlabs_verify import NOW, _hcl_record
from test_teamtailor_discovery_preparation import repo, setup  # noqa: F401
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import (
    _request_deadline,
    recurring_profile_control_sha256,
    route_precharged_page,
)
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.teamtailor_discovery_preparation import (
    PublicationPreparationGrant,
    TeamtailorDiscoveryPreparation,
)


@pytest.mark.parametrize("case", ["success", "rate_limit", "expiry", "changed_profile", "priority", "priority_reverse", "freshness", "freshness_reverse"])
def test_same_run_native_proof_prepared_once_without_second_fetch(repo, monkeypatch, tmp_path, case):  # noqa: F811
    brief, sheet, dest, prior = setup(repo, monkeypatch, tmp_path)
    grant=PublicationPreparationGrant(prior.config,prior.client_id,prior.profile_id,prior.brief_sha256,
        prior.destination_sha256,(("teamtailor",frozenset({BOARD})),),prior.expires_at,3,
        reservation_id=str(uuid4()),reservation_sha256='f'*64)
    store=DeferredReviewStore(repo,profile_id=grant.profile_id,key=KEY)
    current=[NOW]
    prep=TeamtailorDiscoveryPreparation(repo,grant,store,database=Path(repo.path),clock=lambda:current[0])
    approved={'greenhouse:fixture':'Synthetic'}
    digest=provisioning_payload_sha256(approved)
    snapshot=RecurringRegistrySnapshot(tuple(approved.items()),'a'*64,None,digest,'mixed',False,NOW)
    profile=ClientDeliveryProfileStore(repo).get(brief.client_id,dest.destination_id)
    run=VerifiedRecurringRun(1,'b'*40,NOW,'primary',NOW)
    scope=VerifiedStandingHeadcountScope(run,'c'*64,NOW+timedelta(minutes=30),grant.brief_sha256,
        _stable_brief_fingerprint(brief),recurring_profile_control_sha256(profile,grant.destination_sha256),
        prep.registration.brief_revision,'us',50,True,True,True,True,True,digest,snapshot)
    record=_hcl_record('tt-scoped',URL,'teamtailor',country='US',source_posting_id=POST)
    record['postings'][0]['application_url']['value']=APPLY
    lead=extract_headcountlabs_lead(record,region='us',allowed_countries={'US'},brief=brief)
    leads=(lead,)
    if case=='expiry':
        core=_hcl_record('core-scoped','https://job-boards.greenhouse.io/fixture/jobs/1234567',
                         'greenhouse',country='US',source_posting_id='1234567')
        core_lead=extract_headcountlabs_lead(core,region='us',allowed_countries={'US'},brief=brief)
        assert core_lead.ats_candidate['target_identity']=='greenhouse:fixture'
        leads+=(core_lead,)
    if case in ("priority", "priority_reverse"):
        core_leads = tuple(extract_headcountlabs_lead(
            _hcl_record(f"core-{post_id}", f"https://job-boards.greenhouse.io/fixture/jobs/{post_id}",
                        "greenhouse", country="US", source_posting_id=post_id),
            region="us", allowed_countries={"US"}, brief=brief)
            for post_id in ("1234567", "7654321"))
        assert all(item.ats_candidate["target_identity"] == "greenhouse:fixture" for item in core_leads)
        leads = core_leads + leads if case == "priority" else leads + core_leads
    budget = 3
    if case in ("freshness", "freshness_reverse"):
        budget = 2
        old_post = "987654"
        old_url = f"https://{BOARD}.teamtailor.com/jobs/{old_post}-software-engineer"
        stale_record = _hcl_record('tt-stale', old_url, 'teamtailor', country='US',
            source_posting_id=old_post, source_posted_at=(NOW-timedelta(hours=80)).isoformat())
        stale_record['postings'][0]['application_url']['value'] = old_url + '/applications/new'
        stale_record['postings'][0]['first_seen_at'] = (NOW-timedelta(hours=80)).isoformat()
        old_lead=extract_headcountlabs_lead(stale_record,region='us',allowed_countries={'US'},brief=brief)
        assert old_lead.private_review_url and old_lead.rejection_reason in (None,'unsupported_source')
        leads = (old_lead, lead) if case == "freshness" else (lead, old_lead)
    settled=RecurringDiscoveryPage(NOW,leads,(),(),_scope=scope)
    detail={**DETAIL,'applicantLocationRequirements':{'@type':'Country','name':'United States'}}
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        assert request.method=='GET'
        if case in ("freshness", "freshness_reverse") and str(request.url)==old_url:
            old_date=(NOW-timedelta(hours=80)).isoformat()
            old_detail={**detail,'identifier':{**detail['identifier'],'value':old_post},'datePosted':old_date}
            return page(old_detail,published=old_date,extra=f'<a href="{old_url}/applications/new">Apply</a>')
        if str(request.url)==URL:
            if case=='expiry':
                current[0]=grant.expires_at
            return page(detail,extra=ANCHOR)
        if str(request.url)==APPLY:
            if case=='changed_profile':
                ClientDeliveryProfileStore(repo).update_controls(profile,daily_quota=6)
            headers={'content-type':'text/html'}
            if case=='rate_limit':
                headers['retry-after']='30'
            return httpx.Response(200,text=FORM,headers=headers)
        if case in ("priority", "priority_reverse") and request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(404)
        pytest.fail("unexpected request")
    with httpx.Client(transport=httpx.MockTransport(respond),trust_env=False) as client:
        # A changed map cannot consume the page or make an employer request.
        with pytest.raises(IndexJournalHeld):
            route_precharged_page(settled,scope,preparation=prep,approved_companies={'greenhouse:other':'Synthetic'},
                                  brief=brief,client=client,now=NOW,max_employer_requests=budget,prepare_native=True)
        assert calls==[]
        prep.page['old']=(None,None)
        with pytest.raises(IndexJournalHeld):
            route_precharged_page(settled,scope,preparation=prep,approved_companies=approved,
                                  brief=brief,client=client,now=NOW,max_employer_requests=budget,prepare_native=True)
        prep.page.clear()
        assert calls==[]
        if case in ("expiry", "changed_profile"):
            with pytest.raises(IndexJournalHeld):
                route_precharged_page(settled,scope,preparation=prep,approved_companies=approved,
                    brief=brief,client=client,now=NOW,max_employer_requests=budget,prepare_native=True)
            assert calls==([URL] if case=='expiry' else [URL,APPLY])
            assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None
            assert sheet.append_calls==0
            return
        result=route_precharged_page(settled,scope,preparation=prep,approved_companies=approved,
                                     brief=brief,client=client,now=NOW,max_employer_requests=budget,prepare_native=True)
        if case == "rate_limit":
            assert calls == [URL, APPLY]
            assert result.get("native_prepared", 0) == 0
            assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None
            assert sheet.append_calls == 0
            return
        expected = [URL, APPLY]
        if case in ("priority", "priority_reverse"):
            assert calls[:2] == expected
            assert len(calls) == 3 and "boards-api.greenhouse.io" in calls[2]
            expected = list(calls)
        assert calls == expected
        assert result["employer_requests_sent"] == len(expected)
        assert result['native_prepared']==result['teamtailor_publication_prepared']==1
        with pytest.raises(IndexJournalHeld):
            route_precharged_page(settled,scope,preparation=prep,approved_companies=approved,
                                  brief=brief,client=client,now=NOW,max_employer_requests=budget,prepare_native=True)
        assert calls == expected
    receipt=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    assert receipt.selected_count==1
    assert len(receipt.request.employer_publication_proofs)==1
    assert receipt.request.employer_publication_proofs[0].source=='teamtailor'
    assert sheet.append_calls==0


def test_time_regression_permanently_holds_remaining_requests():
    times=iter([NOW+timedelta(seconds=2),NOW+timedelta(seconds=1),NOW+timedelta(seconds=3)])
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200)
    with httpx.Client(transport=httpx.MockTransport(respond),trust_env=False) as client:
        with _request_deadline(client,lambda:next(times),NOW,NOW+timedelta(minutes=1)):
            assert client.get('https://example.invalid/first').status_code==200
            for name in ('second','third'):
                with pytest.raises(httpx.RequestError):
                    client.get(f'https://example.invalid/{name}')
        assert not client.event_hooks['request']
    assert calls==['https://example.invalid/first']
