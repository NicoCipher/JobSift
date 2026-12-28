"""Owner-pinned standing scope: no provider/database interaction."""
import hashlib
import hmac
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx

from job_scout import headcount_source_only_host as host
from job_scout import index_recurring_standing_scope as standing
from job_scout.domain.models import SearchBrief
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import IndexJournalHeld


class StandingTests(unittest.TestCase):
    def test_policy_must_bind_current_account_and_registry_and_downstream(self):
        now=datetime(2026,12,27,14,25,tzinfo=UTC)
        run=VerifiedRecurringRun(1,'a'*40,now.replace(minute=0),'primary',now)
        brief=SearchBrief.model_validate({'client_id':'fixture','target_roles':['Software Engineer'],
            'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
            'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
            'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
        stored=provisioning_payload_sha256(brief.model_dump(mode='json'))
        stable=_stable_brief_fingerprint(brief)
        registry=provisioning_payload_sha256({'greenhouse:fixture':'Fictional'})
        snapshot=RecurringRegistrySnapshot((('greenhouse:fixture','Fictional'),),'b'*64,None,registry,'core',False,now)
        account=standing.CurrentRecurringAccountWitness(now,now,datetime(2026,12,23,8,2,37,tzinfo=UTC),
            123,True,True,True,True,True,True)
        profile=standing.CurrentRecurringProfileWitness(now,'e'*64,registry,stored,stable,1,True,True)
        key=b'k'*32
        p={'version':'jobsift-recurring-headcount-v1','source_repository_id':standing.REPOSITORY_ID,
            'owner_id':standing.OWNER_ID,'workflow':standing.WORKFLOW,'approved_head':run.head,
            'environment_id':account.environment_id,'baseline_run_id':standing.BASELINE_RUN_ID,
            'baseline_head':standing.BASELINE_HEAD,'baseline_at':standing.BASELINE_AT.isoformat(),
            'secret_name':'HEADCOUNTLABS_API_KEY','key_updated_at':account.key_updated_at.isoformat(),
            'app_id':int(standing.APP_ID),'installation_id':int(standing.INSTALLATION_ID),
            'journal_repository_id':int(standing.JOURNAL_REPO_ID),'journal_ref':standing.JOURNAL_REF,
            'journal_root':standing.FIRST_PIN.head,'journal_root_parent':standing.FIRST_PIN.parent,
            'journal_root_digest':standing.FIRST_PIN.ciphertext_sha256,'sole_account_consumer':True,
            'paid_usage_off':True,'other_sources_held':True,'region':'us','max_records':50,
            'stored_brief_sha256':stored,'stable_brief_sha256':stable,'managed_revision':1,
            'profile_control_sha256':profile.profile_control_sha256,'approved_registry_sha256':registry,
            'issued_at':(now-timedelta(minutes=5)).isoformat(),'expires_at':(now+timedelta(hours=1)).isoformat(),
            'account_binding':hmac.new(key,b'fixture',hashlib.sha256).hexdigest()}
        def call(policy=p,aw=account,pw=profile,rs=snapshot):
            raw=standing._canonical(policy)
            return standing.parse_standing_headcount_policy(raw,expected_sha256=hashlib.sha256(raw).hexdigest(),
                run=run,now=now,account_key='fixture',checkpoint_key=key,brief=brief,account_witness=aw,profile_witness=pw,registry_snapshot=rs)
        scope=call()
        self.assertEqual(scope.approved_registry_sha256,registry)
        self.assertIs(scope.registry_snapshot,snapshot)
        for changed in (None,replace(snapshot,entries=(('greenhouse:other','Fictional'),)),
                replace(snapshot,observed_at=now-timedelta(minutes=31)),
                replace(snapshot,mode='unknown'),replace(snapshot,entries=snapshot.entries*2)):
            with self.assertRaises(IndexJournalHeld): call(rs=changed)
        self.assertEqual(scope.expires_at,now+timedelta(minutes=30))
        with self.assertRaises(IndexJournalHeld): call(pw=replace(profile,approved_registry_sha256='f'*64))
        with self.assertRaises(IndexJournalHeld): call(pw=replace(profile,downstream_verification_admitted=False))
        older=replace(account,key_updated_at=account.key_updated_at-timedelta(days=1))
        with self.assertRaises(IndexJournalHeld): call({**p,'key_updated_at':older.key_updated_at.isoformat()},aw=older)

        source_witness=standing.CurrentRecurringSourceWitness(now,'c'*64,registry,stored,stable,1,'d'*64,True,True)
        source_policy={k:v for k,v in p.items() if k not in {'managed_revision','profile_control_sha256'}}
        source_policy.update(version='jobsift-recurring-source-only-v1', source_revision=1,
            source_config_sha256='c'*64, recipient_sha256='d'*64, output_mode='private_verified_report')
        def source_call(policy=source_policy, witness=source_witness, aw=account):
            raw=standing._canonical(policy)
            return standing.parse_standing_source_only_policy(raw,expected_sha256=hashlib.sha256(raw).hexdigest(),
                run=run,now=now,account_key='fixture',checkpoint_key=key,brief=brief,account_witness=aw,
                source_witness=witness,registry_snapshot=snapshot)
        source_scope=source_call()
        self.assertIs(type(source_scope),standing.VerifiedStandingSourceOnlyScope)
        self.assertNotIsInstance(source_scope,standing.VerifiedStandingHeadcountScope)
        self.assertFalse(hasattr(source_scope,'profile_control_sha256'))
        for changed in (profile,replace(source_witness,source_active=False),
                replace(source_witness,private_verification_admitted=False),
                replace(source_witness,recipient_sha256='f'*64)):
            with self.assertRaises(IndexJournalHeld): source_call(witness=changed)
        with self.assertRaises(IndexJournalHeld): source_call(policy=p)
        with self.assertRaises(IndexJournalHeld): source_call(policy={**source_policy,'output_mode':'sheet'})
        with self.assertRaises(IndexJournalHeld): source_call(aw=replace(account,paid_usage_off=False))
        with self.assertRaises(IndexJournalHeld): call(policy=source_policy,pw=source_witness)

        with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as journal, \
                httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as provider, \
                httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as employer:
            raw=standing._canonical(source_policy)
            host_args={"env":{},"raw_policy":raw,"policy_sha256":hashlib.sha256(raw).hexdigest(),
                "account_witness":account,"source_witness":source_witness,"registry":snapshot,"brief":brief,
                "journal_client":journal,"provider_client":provider,"employer_client":employer,
                "installation_token":"fixture","account_key":"fixture","checkpoint_key":key,"recipient":"fixture",
                "authorize":lambda actual,verified,actual_registry: actual is run and actual_registry is snapshot,
                "clock":lambda:now}
            def run_verified(**kwargs):
                actual=kwargs["scope"]
                self.assertIs(type(actual),standing.VerifiedStandingSourceOnlyScope)
                self.assertTrue(kwargs["authorize"](actual))
                self.assertFalse(kwargs["authorize"](replace(actual)))
                return "fixture-only"
            with patch.object(host,"verify_recurring_run",return_value=run) as verified_run, \
                    patch.object(host,"run_recurring_source_only",side_effect=run_verified) as execute:
                self.assertEqual(host.run_protected_source_only(**host_args),"fixture-only")
                verified_run.assert_called_once()
                execute.assert_called_once()
                with self.assertRaises(IndexJournalHeld):
                    host.run_protected_source_only(**(host_args|{"raw_policy":standing._canonical(p)}))
                execute.assert_called_once()
            with patch.object(host,"verify_recurring_run",side_effect=IndexJournalHeld("fixture")), \
                    patch.object(host,"run_recurring_source_only") as execute:
                with self.assertRaises(IndexJournalHeld): host.run_protected_source_only(**host_args)
                execute.assert_not_called()
            with patch.object(host,"verify_recurring_run") as read_metadata:
                for changes in ({"provider_client":journal},{"journal_client":object()}):
                    with self.assertRaises(IndexJournalHeld): host.run_protected_source_only(**(host_args|changes))
                with patch.dict("os.environ",{"TURSO_DATABASE_URL":"libsql://fixture.invalid"}), self.assertRaises(IndexJournalHeld):
                    host.run_protected_source_only(**host_args)
                journal.event_hooks["request"].append(lambda _request:None)
                with self.assertRaises(IndexJournalHeld): host.run_protected_source_only(**host_args)
                read_metadata.assert_not_called()

        from job_scout.headcount_standing_free_only_policy import (
            CurrentFreeOnlyContinuity,
            VerifiedFreeOnlySetup,
            prepare_standing_free_only_policy,
            verify_standing_free_only_policy,
        )
        from job_scout.storage.shared_index_quota import ProviderFloor

        prior=now-timedelta(hours=3)
        cost_setup=VerifiedFreeOnlySetup(p['account_binding'],account.key_updated_at,'c'*64,prior,288,100000,True,True,True)
        cost_record=prepare_standing_free_only_policy(cost_setup,issued_at=prior,expires_at=prior+timedelta(days=30),authorize=lambda *_:True)
        cost_current=CurrentFreeOnlyContinuity(p['account_binding'],account.key_updated_at,'c'*64,now,'d'*40,
            ProviderFloor(now.date().isoformat(),now.strftime('%Y-%m'),288,3),300,True,True,True,True,True,True,True)
        cost=verify_standing_free_only_policy(cost_record,expected_sha256=hashlib.sha256(cost_record).hexdigest(),
            current=cost_current,now=now,account_key='fixture',checkpoint_key=key,planned_records=50)
        free_account=standing.CurrentRecurringStandingAccountWitness(now,account.key_updated_at,account.environment_id,
            True,True,True,True,True)
        free_policy={k:v for k,v in source_policy.items() if k!='paid_usage_off'}
        free_policy.update(version='jobsift-recurring-source-only-standing-free-v1',free_only_policy_sha256=cost.policy_sha256)
        free_raw=standing._canonical(free_policy)
        def free_call(aw=free_account,record=free_raw,cost_policy=cost):
            return standing.parse_standing_source_only_policy(record,expected_sha256=hashlib.sha256(record).hexdigest(),
                run=run,now=now,account_key='fixture',checkpoint_key=key,brief=brief,account_witness=aw,
                source_witness=source_witness,registry_snapshot=snapshot,free_only_cost_policy=cost_policy)
        free_scope=free_call()
        # A one-time standing setup is not a fresh egress grant every day.
        # Keep the near-term deadline bound to the current independent witness.
        long_scope={**free_policy,'expires_at':(now+timedelta(days=15)).isoformat()}
        long_verified=free_call(record=standing._canonical(long_scope))
        self.assertEqual(long_verified.expires_at,free_scope.expires_at)
        with self.assertRaises(IndexJournalHeld):
            free_call(record=standing._canonical({**free_policy,'expires_at':(now+timedelta(days=31)).isoformat()}))
        with self.assertRaises(IndexJournalHeld):
            source_call(policy={**source_policy,'expires_at':(now+timedelta(days=15)).isoformat()})
        self.assertFalse(free_scope.paid_usage_off_verified)
        self.assertIs(free_scope.free_only_cost_policy,cost)
        with self.assertRaises(IndexJournalHeld): free_call(aw=account)
        with self.assertRaises(IndexJournalHeld): free_call(record=standing._canonical(source_policy))
        with self.assertRaises(IndexJournalHeld): free_call(cost_policy=None)
        with self.assertRaises(IndexJournalHeld): free_call(cost_policy=replace(cost,source_config_sha256='f'*64))
