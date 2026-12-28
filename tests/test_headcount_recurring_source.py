"""One shared recurring hour, daily bootstrap and all-ATS list consideration."""
import hashlib
import hmac
import json
import os
import socket
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from test_shared_index_journal import NOW, JournalFixture

from job_scout import headcount_recurring_source as source
from job_scout.domain.models import SearchBrief
from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import IndexJournalHeld


class Fixture(JournalFixture):
    def confirmed_successor_pin(self):
        assert self.record==self.child
        return self.pin()


class RecurringSourceTests(unittest.TestCase):
    def test_native_candidates_are_reported_separately_not_authorized(self):
        optional = ('personio','teamtailor','recruitee','pinpoint','breezy','gem')
        records = [{'postings': [{'source': p}]} for p in optional]
        leads = [source.HeadcountLabsLead(job_id=f'fixture-{p}', region='us',
                    employer_name='Fictional', title='Software Engineer', source_platform=p,
                    discovered_url=None, ats_candidate=None, rejection_reason='unsupported_source',
                    private_review_url='https://example.invalid/fixture', provider_posting_id='fixed')
                 for p in optional]
        leads.append(replace(leads[0], job_id='unresolved', private_review_url=None))
        present, selected, native = map(dict, source._coverage(records, leads))
        self.assertTrue(all(present[p] == native[p] == 1 for p in optional))
        self.assertEqual(selected, dict.fromkeys(source.ATS_PROVIDERS, 0))
        self.assertEqual(sum(native.values()), len(optional))

    def test_ashby_closed_sibling_kept_across_index_ids_and_page_claim_once(self):
        from types import SimpleNamespace

        from job_scout.headcount_precharged_verification import _authorized
        posting = '11111111-1111-4111-8111-111111111111'
        brief = SearchBrief.model_validate({'client_id':'synthetic','target_roles':['Software Engineer'],
            'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
            'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
            'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
        positive = source.HeadcountLabsLead(job_id='first-id', region='us', employer_name='Fictional',
            title='Software Engineer', source_platform='ashby',
            discovered_url=f'https://jobs.ashbyhq.com/fixture/{posting}',
            ats_candidate={'source':'ashby','target_identity':'ashby:fixture'}, rejection_reason=None,
            provider_posting_id=posting)
        negative = replace(positive, job_id='second-id', ats_candidate=None,
            rejection_reason='closed_application', source_posting_evidence={'latest_application_check':{'result':'closed'}})
        preparation = SimpleNamespace(includes=lambda p,b: p=='ashby' and b=='fixture')
        approved = {'ashby:fixture':'Fictional'}
        self.assertTrue(_authorized(positive,approved,preparation,brief))
        self.assertTrue(_authorized(negative,approved,preparation,brief))
        self.assertFalse(_authorized(negative,{},preparation,brief))
        claim = source._VerificationClaim()
        claim.take()
        with self.assertRaises(IndexJournalHeld): claim.take()

    def test_actual_core_reject_parser_retains_cross_record_closure(self):
        from job_scout.headcount_precharged_verification import _core_held, _core_negative_holds
        brief = SearchBrief.model_validate({'client_id':'synthetic','target_roles':['Software Engineer'],
            'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
            'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
            'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
        cases = [('greenhouse','5248485007','https://job-boards.greenhouse.io/fixture/jobs/5248485007'),
                 ('smartrecruiters','744000151578534','https://jobs.smartrecruiters.com/Fixture/744000151578534-software-engineer')]
        for provider,posting,url in cases:
            def extract(job_id,outcome,provider=provider,posting=posting,url=url):
                record={'job_id':job_id,'currentness':'current','stale':False,
                    'employer_name':{'state':'known','value':'Fictional'},
                    'title':{'state':'known','value':'Software Engineer'},
                    'work_arrangement':{'state':'known','value':'remote'},
                    'locations':[{'state':'known','value':{'country':'US'}}],
                    'postings':[{'source':provider,'source_posting_id':f' {posting} ' if outcome=='closed' else posting,'posting_status':'listed',
                         'posting_url':{'state':'known','value':url},'application_url':{'state':'known','value':url},
                         'latest_application_check':{'result':outcome}}]}
                return source.extract_headcountlabs_lead(record,region='us',allowed_countries={'US'},brief=brief)
            positive=extract('first','available')
            negative=extract('different','closed')
            self.assertIsNone(positive.rejection_reason)
            self.assertEqual(negative.rejection_reason,'closed_application')
            self.assertIsNone(negative.provider_posting_id)
            self.assertTrue(_core_held(positive,_core_negative_holds((positive,negative))))

    def test_daily_refresh_then_one_common_list_and_same_hour_replay(self):
        self._daily_refresh()

    def test_daily_refresh_then_one_common_list_after_v3_migration(self):
        with pytest.MonkeyPatch.context() as monkeypatch:
            from test_shared_index_v3_slots import _setup
            checkpoint,_ = _setup(monkeypatch)
        self._daily_refresh(checkpoint=checkpoint)

    def test_source_only_uses_same_hour_accounting_and_v3_cap(self):
        with pytest.MonkeyPatch.context() as monkeypatch:
            from test_shared_index_v3_slots import _setup
            checkpoint,_ = _setup(monkeypatch)
        self._daily_refresh(checkpoint=checkpoint,source_only=True)

    def test_source_only_uses_legacy_period_without_double_charge(self):
        self._daily_refresh(source_only=True)

    def test_standing_free_only_cost_uses_exact_ready_predecessor_without_bootstrap(self):
        with pytest.MonkeyPatch.context() as monkeypatch:
            from test_shared_index_v3_slots import _setup
            checkpoint,floor = _setup(monkeypatch)
        self._daily_refresh(checkpoint=checkpoint,source_only=True,standing_cost=True,ready_floor=floor)

    def _daily_refresh(self, *, checkpoint=None, source_only=False, standing_cost=False, ready_floor=None):
        key=os.urandom(32)
        fixture=Fixture(key)
        if checkpoint is not None:
            from job_scout.storage.shared_index_checkpoint_encryption import seal_counter_checkpoint
            from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
            from job_scout.storage.shared_index_journal import (
                JOURNAL_REF,
                REPOSITORY_ID,
                IndexCheckpointRecord,
            )
            fixture.record=IndexCheckpointRecord("a"*40,"b"*40,seal_counter_checkpoint(
                decode_counter_checkpoint(checkpoint),key=key,repository_id=REPOSITORY_ID,
                ref=JOURNAL_REF,parent="b"*40))
        account='synthetic-key'
        tomorrow=NOW+timedelta(days=1)
        if standing_cost:
            from test_shared_index_reset_migration import JAN

            tomorrow=JAN
        run=VerifiedRecurringRun(123,'a'*40,tomorrow.replace(minute=0,second=0,microsecond=0),'primary',tomorrow)
        brief=SearchBrief.model_validate({'client_id':'synthetic','target_roles':['Software Engineer'],
            'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
            'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
            'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
        registry=provisioning_payload_sha256({'greenhouse:fixture':'Synthetic'})
        snapshot=source.RecurringRegistrySnapshot((('greenhouse:fixture','Synthetic'),),'b'*64,None,registry,'core',False,tomorrow)
        scope=source.VerifiedStandingHeadcountScope(run,hmac.new(key,account.encode(),hashlib.sha256).hexdigest(),
            tomorrow+timedelta(minutes=30),provisioning_payload_sha256(brief.model_dump(mode='json')),
            _stable_brief_fingerprint(brief),'c'*64,1,'us',50,True,True,True,True,True,registry,snapshot,tomorrow,
            'e'*64 if checkpoint is not None else None)
        if source_only:
            scope=source.VerifiedStandingSourceOnlyScope(run,scope.account_binding,scope.expires_at,
                scope.stored_brief_sha256,scope.stable_brief_sha256,'c'*64,1,'d'*64,'us',50,
                True,True,True,True,True,registry,snapshot,tomorrow,'e'*64)
        if standing_cost:
            from job_scout.headcount_standing_free_only_policy import (
                CurrentFreeOnlyContinuity,
                VerifiedFreeOnlySetup,
                prepare_standing_free_only_policy,
                verify_standing_free_only_policy,
            )

            previous=tomorrow-timedelta(days=1)
            setup=VerifiedFreeOnlySetup(scope.account_binding,previous-timedelta(days=1),'c'*64,previous,288,100000,True,True,True)
            raw=prepare_standing_free_only_policy(setup,issued_at=previous,expires_at=previous+timedelta(days=30),authorize=lambda *_:True)
            current=CurrentFreeOnlyContinuity(scope.account_binding,setup.key_updated_at,'c'*64,tomorrow,fixture.pin().head,
                ready_floor,ready_floor.records,True,True,True,True,True,True,True)
            cost=verify_standing_free_only_policy(raw,expected_sha256=hashlib.sha256(raw).hexdigest(),current=current,
                now=tomorrow,account_key=account,checkpoint_key=key,planned_records=50)
            scope=replace(scope,paid_usage_off_verified=False,free_only_cost_policy=cost,expires_at=min(scope.expires_at,cost.expires_at))
        calls=[]
        prior_records=ready_floor.records if standing_cost else 3 if checkpoint is not None else 0
        def handler(_transport,request):
            calls.append(request.url.path)
            analytics=request.url.path=='/v1/usage/analytics'
            self.assertEqual(fixture.creations,1 if analytics or standing_cost else 3)
            reqs=ready_floor.requests+1 if standing_cost else 1 if analytics else 2
            fields={'content-type':'application/json','X-Data-Requests-Window':'day',
                'X-Data-Requests-Used':str(reqs),'X-Data-Requests-Limit':'1000',
                'X-Data-Requests-Remaining':str(1000-reqs),'X-Data-Records-Used':str(prior_records if analytics else prior_records+1),
                'X-Data-Records-Limit':'100000','X-Data-Records-Remaining':str(100000-prior_records-int(not analytics)),
                'X-Data-Records-Charged':'0' if analytics else '1',
                'X-Data-Records-Reset':_month_reset(tomorrow).strftime('%Y-%m-%dT%H:%M:%SZ')}
            if analytics:
                body={'query_timestamp':tomorrow.isoformat(),'time_basis':_TIME_BASIS,'group_by':None,'data':[]}
            else:
                self.assertEqual(request.url.path,'/v1/jobs')
                self.assertEqual(request.url.params['limit'],'50')
                self.assertEqual(request.url.params['title_advanced'],'(software) AND engineer')
                self.assertEqual(request.url.params['country'],'US')
                self.assertEqual(request.url.params['work_arrangement'],'remote')
                self.assertEqual(request.url.params['currentness'],'current')
                self.assertEqual(request.url.params['stale'],'false')
                self.assertEqual(request.url.params['posted_since'],(tomorrow-timedelta(hours=84)).strftime('%Y-%m-%dT%H:%M:%SZ'))
                self.assertNotIn('has_application_url',request.url.params)
                def posting(board, ident):
                    url=f'https://job-boards.greenhouse.io/{board}/jobs/{ident}'
                    return {'source':'greenhouse','posting_status':'listed',
                        'source_posting_id':ident,'application_url':url,'posting_url':url}
                postings=[posting('other','456'),posting('fixture','123')]+[
                    {'source':p,'posting_status':'listed'} for p in source.ATS_PROVIDERS if p!='greenhouse']
                body={'data':[{'job_id':'fixture','currentness':'current','stale':False,
                    'employer_name':{'state':'known','value':'Fictional'},
                    'title':{'state':'known','value':'Software Engineer'},
                    'work_arrangement':{'state':'known','value':'remote'},
                    'locations':[{'state':'known','value':{'country':'US'}}], 'postings':postings}]}
            return httpx.Response(200,headers=fields,stream=httpx.ByteStream(json.dumps(body).encode()))
        with patch.object(httpx.HTTPTransport,'handle_request',handler), \
                patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
                patch.object(source,'resolve_recurring_predecessor',side_effect=lambda *_a,**_k:fixture.pin()), \
                patch.object(source,'_verify_rules'),patch.object(source,'_writer',return_value=fixture), \
                httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as provider, \
                httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as github:
            def call(current=scope):
                return source.produce_recurring_page(current,journal_client=github,installation_token='synthetic-app',
                    provider_client=provider,account_key=account,checkpoint_key=key,brief=brief,clock=lambda:tomorrow)
            with self.assertRaises(IndexJournalHeld):
                source.produce_recurring_page(replace(scope,stable_brief_sha256='d'*64),journal_client=github,
                    installation_token='synthetic-app',provider_client=provider,account_key=account,
                    checkpoint_key=key,brief=brief,clock=lambda:tomorrow)
            for bad in (replace(scope,registry_snapshot=None),
                    replace(scope,registry_snapshot=replace(snapshot,entries=(('greenhouse:other','Synthetic'),))),
                    replace(scope,registry_snapshot=replace(snapshot,observed_at=tomorrow-timedelta(minutes=31))),
                    replace(scope,registry_snapshot=replace(snapshot,mode='invalid')),
                    replace(scope,approved_registry_sha256='f'*64),replace(scope,registry_issued_at=None)):
                with self.assertRaises(IndexJournalHeld): call(bad)
            self.assertEqual(calls,[])
            self.assertEqual(fixture.creations,0)
            page=call()
            assert page._settlement.checkpoint_head==fixture.pin().head
            assert page._settlement.settled_count==1 and page._settlement.held_count==0
            if source_only:
                self.assertIs(type(page._scope),source.VerifiedStandingSourceOnlyScope)
                self.assertFalse(hasattr(page._scope,'profile_control_sha256'))
            self.assertEqual(dict(page.present),dict.fromkeys(source.ATS_PROVIDERS,1))
            self.assertEqual(len(page.leads),1)
            self.assertEqual(page.leads[0].ats_candidate['target_identity'],'greenhouse:fixture')
            self.assertEqual(page.leads[0].provider_posting_id,'123')
            self.assertEqual(dict(page.selected)['greenhouse'],1)
            expected=['/v1/jobs'] if standing_cost else ['/v1/usage/analytics','/v1/jobs']
            self.assertEqual(calls,expected)
            self.assertEqual(fixture.creations,2 if standing_cost else 4)
            with self.assertRaises(IndexJournalHeld):
                call()
            self.assertEqual(calls,expected)

