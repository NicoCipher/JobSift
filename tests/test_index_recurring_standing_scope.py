"""Owner-pinned standing scope: no provider/database interaction."""
import hashlib
import hmac
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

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
