"""Synthetic exact artifact -> native recheck; description storage remains held."""
import hashlib
import os
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from job_scout.application_proof import probe_application
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import BatchConflict
from job_scout.domain.models import SearchBrief
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.matching.matcher import match_job
from job_scout.private_delivery_evidence import (
    PrivateDeliveryEvidence,
    PrivateJobProjection,
    seal_private_delivery_evidence,
    utc_text,
)
from job_scout.private_delivery_receiver import (
    PrivateDeliveryFixtureScope,
    PrivateDeliveryHeld,
    fixture_scope_sha256,
    recheck_private_delivery_fixture,
)
from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

BOARD = 'fictional'
POST = '7000000000'
CANONICAL = f'https://jobs.smartrecruiters.com/{BOARD}/{POST}-role'
FORM = '<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'

class Gateway:
    def __init__(self):
        self.rows=[['Role', 'Company', 'URL']]
        self.appends=0
        self.lose_ack=False
    def sheet_metadata(self, value):
        return [{'sheet_id': 17, 'title': 'Jobs'}]
    def read_rows(self, value, tab):
        return [row.copy() for row in self.rows]
    read_table_rows=read_rows
    def append_table_rows(self, value, tab, rows):
        self.rows.extend(row.copy() for row in rows)
        self.appends += 1
        if self.lose_ack:
            self.lose_ack=False
            raise OSError("synthetic lost append ack")

class Receiver(unittest.TestCase):
    def case(self, scenario):
        now = datetime.now(UTC)
        posted = now - timedelta(hours=8)
        brief = SearchBrief.model_validate({'client_id': 'fixture', 'target_roles': ['Software Engineer'], 'preferred_terms': ['software'],
            'target_market': {'countries': ['United States'], 'intent': 'must', 'unknown_policy': 'reject'},
            'work_mode': {'modes': ['remote'], 'intent': 'must', 'unknown_policy': 'reject'}})
        blank_success = {'compact-blank', 'compact-blank-rejection', 'compact-blank-needs-review'}
        mandatory_scenarios = blank_success | {'compact-unmatched-preference', 'compact-prefer-rule', 'compact-permissive-must'}
        if scenario in mandatory_scenarios:
            raw = brief.model_dump(mode='json')
            raw['posting_freshness'] = {'max_age_hours': 72, 'unknown_policy': 'reject'}
            raw['target_market']['unknown_policy'] = 'review'
            raw['work_mode']['unknown_policy'] = 'review'
            raw['preferred_terms'] = ['rust'] if scenario == 'compact-unmatched-preference' else []
            if scenario == 'compact-prefer-rule':
                raw['employment_type'] = {'intent': 'prefer', 'types': ['contract']}
            if scenario == 'compact-permissive-must':
                raw['employment_type'] = {'intent': 'must', 'types': ['full_time'], 'unknown_policy': 'allow'}
            brief = SearchBrief.model_validate(raw)
        calls = []
        def handler(request):
            calls.append(str(request.url))
            if request.url.host == 'api.smartrecruiters.com':
                if scenario == 'closed' and len(calls) > 2:
                    return httpx.Response(410)
                return httpx.Response(200,json={'id':POST, 'name':'Senior Software Engineer', 'active':True,
                    'releasedDate':posted.isoformat(),'postingUrl':CANONICAL,'applyUrl':CANONICAL+'/apply',
                    'company':{'identifier':BOARD,'name':'Fictional'},
                    'location':{'country':'us','remote':True,'city':'Remote'},
                    'jobAd':{'sections':{'jobDescription':{'text':'Develop software remotely. Fictional private body.' + ' Build software.' * 40}}}})
            return httpx.Response(200,text=FORM,headers={'Content-Type':'text/html'})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{},clear=True), \
            patch.object(socket.socket,'connect',side_effect=AssertionError('network denied')), \
            patch('socket.getaddrinfo',side_effect=AssertionError('DNS denied')), \
            httpx.Client(transport=httpx.MockTransport(handler),trust_env=False) as client:
            repo=SQLiteRepository(Path(tmp)/'fixture.db')
            gateway=Gateway()
            dest=ClientSheetDestinationStore(repo).register_google_sheet(client_id=brief.client_id,destination_id='fixture-dest',
                display_name='Fixture', spreadsheet='fixture-sheet',tab_name='Jobs',column_mapping={'Job Title':'Role','Company Name':'Company','Job Link':'URL'},gateway=gateway)
            ClientDeliveryProfileStore(repo).upsert(client_id=brief.client_id,destination_id=dest.destination_id,
                sourcing_plan_id='fixture-plan',daily_quota=1,timezone='UTC',status='paused' if scenario=='paused' else 'active',delivery_mode='review')
            if scenario.startswith('compact'):
                from job_scout.operator_clients import OperatorClientStore
                managed=OperatorClientStore(repo).upsert(client_id=brief.client_id,display_name='Fixture',destination_id=dest.destination_id,
                    destination_name='Fixture',sourcing_plan_id='fixture-plan',brief=brief)
            observed=observe_exact_core_posting(ExactPostingRequest({'source':'smartrecruiters','coordinates':{'board':BOARD}},'Fictional',POST,None),
                origin=DiscoveryOrigin('headcountlabs','fixture-record',{}),client=client,now=now)
            job=observed.job
            self.assertIsNotNone(job)
            match=match_job(job,brief)
            self.assertEqual(match.decision.value, 'possible_match' if scenario in mandatory_scenarios else 'strong_match')
            form=probe_application(job,client,remaining_requests=1,retain_observed_form_url=True)
            self.assertEqual(form.status,'visible_application_controls')
            fields={'id','source','source_job_id','source_board_id','title','company','employer_id','job_url','canonical_url','apply_url','location_text','country','region','remote_status','employment_type','seniority','content_fingerprint','discovered_via'}
            projection=PrivateJobProjection(**job.model_dump(mode='json',include=fields),eligible_countries=tuple(sorted(job.eligible_countries)),posted_at=utc_text(job.posted_at),discovered_at=utc_text(job.discovered_at),last_seen_at=utc_text(job.last_seen_at),lever_recurring_attendance=False)
            evidence=PrivateDeliveryEvidence(job=projection,source='headcountlabs',source_record_id='fixture-record',region='us',client_id=brief.client_id,brief_sha256=_stable_brief_fingerprint(brief),matcher_version=match.matcher_version,decision=match.decision.value,mandatory_only_verified='mandatory_only_verified' if scenario in mandatory_scenarios else None,match_evaluated_at=utc_text(now),detail_observed_at=utc_text(now),form_observed_at=utc_text(now),form_url=form.form_url,form_requests=1,form_body_sha256=form.body_sha256,requires_employer_recheck=True)
            key=generate_recipient_key()
            body=seal_private_delivery_evidence(recipient_public_key(key),evidence,run_id=1,attempt=1,head_sha='a'*40)
            scope=PrivateDeliveryFixtureScope(1,1,'a'*40,hashlib.sha256(body).hexdigest(),str(uuid4()),utc_text(now+timedelta(minutes=10)),2,brief.client_id,delivery_profile_control_id(brief.client_id,dest.destination_id),dest.destination_id,dest.config_sha256,dest.spreadsheet_id,dest.sheet_id,_stable_brief_fingerprint(brief),'smartrecruiters',BOARD,'Fictional',allow_compact_prepare=scenario.startswith('compact'),
                managed_revision=managed.brief_revision if scenario.startswith('compact') else None,
                managed_brief_sha256=managed.brief_sha256 if scenario.startswith('compact') else None)
            def invoke(*, envelope=body):
                return recheck_private_delivery_fixture(repository=repo,client=client,brief=brief,scope=scope,expected_scope_sha256=fixture_scope_sha256(scope),envelope=envelope,recipient_key=key,now=now,prepare_compact=scenario.startswith('compact'))
            if scenario in mandatory_scenarios - blank_success:
                with self.assertRaises(PrivateDeliveryHeld): invoke()
                self.assertEqual(len(calls), 2)
                self.assertEqual(gateway.appends, 0)
                with repo.connect() as c:
                    self.assertEqual(c.execute('SELECT COUNT(*) AS n FROM jobs').fetchone()['n'], 0)
                return
            if scenario.startswith('compact'):
                from job_scout.domain.models import Job
                from job_scout.orchestration.daily_batch import finalize_daily_batch
                if scenario == 'compact-duplicate':
                    alias=Job.model_validate({**job.model_dump(mode="json"),"id":"prior-copy",
                        "source_job_id":"7000000001","job_url":CANONICAL.replace(POST,"7000000001"),
                        "canonical_url":CANONICAL.replace(POST,"7000000001"),
                        "apply_url":CANONICAL.replace(POST,"7000000001")+"/apply"})
                    repo.upsert_job(alias)
                    repo.mark_exported(alias.id,brief.client_id,dest.logical_uri)
                    self.assertEqual(len(invoke().items),0)
                    self.assertEqual(gateway.appends,0)
                    return
                if scenario == 'compact-revision':
                    OperatorClientStore(repo).upsert(client_id=brief.client_id,display_name='Fixture',destination_id=dest.destination_id,
                        destination_name='Fixture',sourcing_plan_id='fixture-plan',brief=brief)
                    with self.assertRaises(PrivateDeliveryHeld): invoke()
                    self.assertEqual(len(calls),2)
                    return
                if scenario == 'compact-existing':
                    repo.upsert_job(job)
                    with self.assertRaises(PrivateDeliveryHeld): invoke()
                    with repo.connect() as c:
                        original=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()["payload_json"])
                    self.assertEqual(original.description_text,job.description_text)
                    return
                batch=invoke()
                self.assertEqual(len(batch.items),1)
                proof = batch.request.employer_publication_proofs[0]
                self.assertEqual(proof.mandatory_only_verified, 'mandatory_only_verified' if scenario in blank_success else None)
                if scenario not in blank_success:
                    self.assertNotIn('mandatory_only_verified', proof.model_dump(mode='json'))
                self.assertEqual(len(calls),4)
                with repo.connect() as c:
                    row=c.execute('SELECT payload_json FROM jobs').fetchone()
                    stored=Job.model_validate_json(row['payload_json'])
                    self.assertIsNone(stored.description_text)
                    self.assertIsNone(stored.description_html)
                    self.assertNotIn('Fictional private body',row['payload_json'])
                self.assertEqual(match_job(stored,brief).decision.value,'reject')
                self.assertEqual(repo.select_deliveries([job],brief.client_id,dest.logical_uri),[])
                from job_scout.orchestration.daily_batch import prepare_daily_batch
                if scenario in {'compact-blank-rejection', 'compact-blank-needs-review'}:
                    import json

                    from job_scout.compact_core_proof import (
                        MARKER,
                        compact_payload_digest,
                        match_digest,
                    )
                    from job_scout.storage.daily_batches import posting_evidence

                    store = DailyBatchStore(repo, initialize=False)
                    with repo.connect() as c:
                        original = store._candidates(c, brief.client_id, (job.id,), dest.logical_uri,
                                                     batch.request.match_scope_id)[0].match
                        update = ({'rejection_reasons': ['mandatory exclusion']}
                                  if scenario == 'compact-blank-rejection' else
                                  {'matched_reasons': ['needs review: remote uncertain']})
                        malformed = original.model_copy(update=update)
                        # Simulate an internally consistent, but semantically unacceptable,
                        # persisted proof. Digest equality alone cannot authorize publication.
                        forged = proof.model_copy(update={'match_sha256': match_digest(malformed)})
                        altered_job = stored.model_copy(deep=True)
                        altered_job.raw_metadata[MARKER]['provenance_sha256'] = forged.provenance_sha256()
                        forged = forged.model_copy(update={'compact_sha256': compact_payload_digest(altered_job)})
                        self.assertTrue(forged.matches(altered_job))
                        c.execute('UPDATE jobs SET payload_json=? WHERE id=?',
                                  (altered_job.model_dump_json(), job.id))
                        c.execute('UPDATE scoped_job_matches SET matched_reasons_json=?, rejection_reasons_json=? '
                                  'WHERE job_id=? AND client_id=? AND match_scope_id=?',
                                  (json.dumps(malformed.matched_reasons), json.dumps(malformed.rejection_reasons),
                                   job.id, brief.client_id, batch.request.match_scope_id))
                    request = batch.request.model_copy(update={
                        'employer_publication_proofs': (forged,),
                        'idempotency_key': 'malformed-mandatory-proof',
                        'evidence_sha256': store.evidence_digest(brief.client_id, (job.id,),
                                                                 match_scope_id=batch.request.match_scope_id),
                    })
                    self.assertFalse(forged.matches_request_match(request, malformed))
                    self.assertEqual(len(prepare_daily_batch(repository=repo, request=request).items), 0)
                    item = batch.items[0].model_copy(update={'evidence_sha256': posting_evidence(altered_job, malformed)})
                    with repo.connect() as c, self.assertRaisesRegex(BatchConflict, 'compact scope changed'):
                        store._verify_selected(c, batch.model_copy(update={'request': request, 'items': (item,)}))
                    # Exercise the independent current-brief gate inside selection verification.
                    with (
                        patch.object(type(forged), 'matches_request_match', return_value=True),
                        repo.connect() as c,
                        self.assertRaisesRegex(BatchConflict, 'mandatory match changed'),
                    ):
                        store._verify_selected(c, batch.model_copy(update={'request': request, 'items': (item,)}))
                    self.assertEqual(gateway.appends, 0)
                    return
                if scenario == 'compact-provenance':
                    from job_scout.compact_core_proof import MARKER, CoreCompactPublicationProof
                    proof=batch.request.employer_publication_proofs[0]
                    self.assertTrue(proof.matches(stored))
                    self.assertEqual(stored.raw_metadata[MARKER]["provenance_sha256"],proof.provenance_sha256())
                    for update in (
                        {"form_sha256":"f"*64}, {"form_requests":2}, {"artifact_sha256":"e"*64},
                        {"source_record_id":"other-fixture"}, {"verified_at":proof.verified_at+timedelta(milliseconds=1)},
                        {"detail_observed_at":proof.detail_observed_at-timedelta(milliseconds=1)},
                        {"expires_at":proof.expires_at-timedelta(seconds=1)}, {"managed_revision":proof.managed_revision+1},
                        {"match_scope_id":"other-scope"}, {"match_sha256":"d"*64}, {"compact_sha256":"c"*64},
                        {"observed_form_url":proof.canonical_url},
                    ):
                        with self.subTest(field=next(iter(update))):
                            mismatched=CoreCompactPublicationProof.model_validate({**proof.model_dump(),**update})
                            self.assertFalse(mismatched.matches(stored))
                    mismatched=CoreCompactPublicationProof.model_validate({**proof.model_dump(),"form_sha256":"f"*64})
                    request=batch.request.model_copy(update={"employer_publication_proofs":(mismatched,),
                        "idempotency_key":"fixture-provenance-mismatch"})
                    self.assertEqual(len(prepare_daily_batch(repository=repo,request=request).items),0)
                    with repo.connect() as c, self.assertRaises(BatchConflict):
                        DailyBatchStore(repo,initialize=False)._verify_selected(c,batch.model_copy(update={"request":request}))
                    self.assertEqual(gateway.appends,0)
                legacy=batch.request.model_copy(update={"idempotency_key":"missing-compact-proof",
                    "employer_publication_proofs":None})
                self.assertEqual(len(prepare_daily_batch(repository=repo,request=legacy).items),0)
                wrong=batch.request.model_copy(update={"idempotency_key":"foreign-compact-scope","match_scope_id":"foreign"})
                with self.assertRaises(ValueError):
                    prepare_daily_batch(repository=repo,request=wrong)
                if scenario == 'compact-upsert':
                    from job_scout.dedupe.resolver import delivery_keys
                    thin=job.model_copy(update={"description_text":None,"description_html":None})
                    repo.upsert_job(thin)
                    with repo.connect() as c:
                        thin_retained=Job.model_validate_json(c.execute('SELECT payload_json FROM jobs').fetchone()['payload_json'])
                    self.assertEqual(delivery_keys(thin_retained),delivery_keys(job))
                    repo.upsert_job(job)
                    with repo.connect() as c:
                        changed=Job.model_validate_json(c.execute('SELECT payload_json FROM jobs').fetchone()['payload_json'])
                    self.assertIsNone(changed.description_text)
                    self.assertEqual(match_job(changed,brief).decision.value,'reject')
                    self.assertEqual(repo.select_deliveries([job],brief.client_id,dest.logical_uri),[])
                    result=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
                    self.assertNotEqual(result.status,'delivered')
                    self.assertEqual(gateway.appends,0)
                    return
                if scenario == 'compact-expired':
                    class Future(datetime):
                        @classmethod
                        def now(cls, tz=None):
                            return batch.request.observation_expires_at
                    with patch("job_scout.storage.daily_batches.datetime",Future):
                        result=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
                    self.assertNotEqual(result.status,'delivered')
                    self.assertEqual(gateway.appends,0)
                    return
                if scenario == 'compact-match-changed':
                    with repo.connect() as c:
                        c.execute("UPDATE scoped_job_matches SET score=score+1 WHERE job_id=?",(job.id,))
                    result=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
                    self.assertNotEqual(result.status,'delivered')
                    self.assertEqual(gateway.appends,0)
                    return
                if scenario == 'compact-lost-ack':
                    gateway.lose_ack=True
                    result=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
                    self.assertNotEqual(result.status,'delivered')
                    self.assertEqual(gateway.appends,1)
                delivered=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
                self.assertEqual(delivered.status,'delivered')
                self.assertEqual(gateway.appends,1)
                self.assertEqual(finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway).status,'delivered')
                self.assertEqual(gateway.appends,1)
                with self.assertRaises(PrivateDeliveryHeld): invoke()
                self.assertEqual(len(calls),4)
                return
            if scenario=='positive':
                self.assertEqual(invoke(),'verified_recheck_storage_held')
                self.assertEqual(len(calls),4)
                with self.assertRaises(PrivateDeliveryHeld): invoke()
                self.assertEqual(len(calls),4)
            else:
                with self.assertRaises(PrivateDeliveryHeld): invoke(envelope=body+b'x' if scenario=='tampered' else body)
                self.assertEqual(len(calls),3 if scenario=='closed' else 2)
            # Exact existing preparation requires durable candidate/match, even
            # after a successful transient native recheck. No alternative writer.
            with self.assertRaisesRegex(BatchConflict, "missing authoritative posting/match"):
                DailyBatchStore(repo).evidence_digest(brief.client_id,(job.id,),match_scope_id=scope.grant_id)
            with repo.connect() as connection:
                self.assertEqual(connection.execute('SELECT COUNT(*) AS n FROM jobs').fetchone()['n'],0)
    def test_description_removal_is_not_equivalent(self):
        from job_scout.domain.models import Job
        now = datetime.now(UTC)
        job = Job(id="fictional",source="lever",source_job_id="fictional",source_board_id="global:fictional",
            title="Software Engineer",company="Fictional",job_url="https://jobs.lever.co/fictional/fictional",
            canonical_url="https://jobs.lever.co/fictional/fictional",description_text="Develop software. Prohibited requirement.",
            remote_status="remote",eligible_countries={"United States"},posted_at=now,discovered_at=now,
            last_seen_at=now,content_fingerprint="fixture")
        brief = SearchBrief.model_validate({"client_id":"fixture","target_roles":["Software Engineer"],
            "target_market":{"countries":["United States"],"intent":"must","unknown_policy":"reject"},
            "work_mode":{"modes":["remote"],"intent":"must","unknown_policy":"reject"},
            "preferred_terms":["software"],"avoid_terms":["Prohibited requirement"]})
        self.assertEqual(match_job(job,brief).decision.value,"reject")
        self.assertEqual(match_job(job.model_copy(update={"description_text":None,"description_html":None}),brief).decision.value,"strong_match")
        from job_scout.compact_core_proof import compact_observation
        from job_scout.dedupe.resolver import delivery_keys
        body="Develop software. Prohibited requirement. " + "word " * 45
        longer=job.model_copy(update={"description_text":body})
        compact=compact_observation(longer,"fixture-scope")
        self.assertEqual(delivery_keys(longer),delivery_keys(compact))
        self.assertEqual(match_job(compact,brief).decision.value,"reject")
        self.assertEqual(match_job(longer,brief).decision.value,"reject")
        self.assertEqual(match_job(longer.model_copy(update={"description_text":"Develop software."}),brief).decision.value,"strong_match")

    def test_compact_actual_shared_writer(self):
        for scenario in ('compact','compact-upsert','compact-lost-ack','compact-expired','compact-match-changed','compact-existing','compact-duplicate','compact-revision','compact-provenance'):
            with self.subTest(scenario=scenario): self.case(scenario)

    def test_blank_preferences_mandatory_only(self):
        for scenario in ('compact-blank', 'compact-blank-rejection', 'compact-blank-needs-review',
                         'compact-unmatched-preference', 'compact-prefer-rule', 'compact-permissive-must'):
            with self.subTest(scenario=scenario): self.case(scenario)

    def test_fixture(self):
        for scenario in ('positive','closed','paused','tampered'):
            with self.subTest(scenario=scenario): self.case(scenario)
