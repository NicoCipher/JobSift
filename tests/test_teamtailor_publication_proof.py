"""Synthetic Teamtailor employer proof through the existing runtime and journal."""
from datetime import datetime, timedelta

import httpx
import pytest
from test_ashby_publication_proof import _batch, repo  # noqa: F401
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job
from job_scout.export.batch_sheets import sheet_destination
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import _europe_rehearsal_brief, verify_and_route_leads
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import TeamtailorPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.teamtailor_publication import (
    stage_teamtailor_publication,
    verify_teamtailor_publication,
)

__all__ = ["migration_database"]

APPLY = URL+"/applications/new"
FORM = '<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'
ANCHOR = f'<a href="{APPLY}">Apply</a>'
BRIEF = US_BRIEF.model_copy(update={"client_id":"teamtailor-proof-fixture"})


def _lead(brief=BRIEF, *, region="us", country="US", url=URL, post=POST):
    return extract_headcountlabs_lead(
        _hcl_record("teamtailor-fixture", url, "teamtailor", source_posting_id=post, country=country),
        region=region, allowed_countries={country}, brief=brief,
    )


def _route(repository, client, destination, *, brief=BRIEF, region="us", country="US", enabled=True,
           cap=3, key="teamtailor-proof"):
    return verify_and_route_leads(
        [_lead(brief,region=region,country=country)], repository=repository, brief=brief, now=NOW,
        client=client, destination=destination, max_employer_requests=cap, idempotency_key=key,
        employer_publication_teamtailor_boards=frozenset({BOARD}) if enabled else frozenset(),
    )


@pytest.mark.parametrize("scenario,requests,selected", [
    ("positive",2,1), ("eu_positive",2,1), ("cutoff",2,1),
    ("disabled",0,0), ("archived_edit",1,0), ("date_only",1,0),
    ("future",1,0), ("published_conflict",1,0), ("wrong_identifier",1,0),
    ("hybrid",1,0), ("other_country",1,0), ("no_anchor",1,0),
    ("hidden_anchor",1,0), ("competing_anchor",1,0), ("closed_form",2,0),
    ("js_only_form",2,0), ("wrong_slug_redirect",2,0), ("budget",1,0),
])
def test_actual_scoped_headcount_teamtailor_route(repo, tmp_path, scenario, requests, selected):  # noqa: F811
    detail = dict(DETAIL)
    article = detail["datePosted"]
    extra = ANCHOR
    brief,region,country=BRIEF,"us","US"
    if scenario=="eu_positive":
        brief=_europe_rehearsal_brief(US_BRIEF,["PL"])
        region,country="eu","PL"
        detail["applicantLocationRequirements"]={"@type":"Country","name":"Poland"}
        detail["jobLocation"]=[{"address":{"addressCountry":"PL"}}]
    elif scenario=="cutoff":
        detail["datePosted"]=article=(NOW-timedelta(hours=72)).isoformat()
    elif scenario=="archived_edit":
        detail["datePosted"]=article=(NOW-timedelta(days=15)).isoformat()
    elif scenario=="date_only":
        detail["datePosted"]=article=NOW.date().isoformat()
    elif scenario=="future":
        detail["datePosted"]=article=(NOW+timedelta(minutes=1)).isoformat()
    elif scenario=="published_conflict":
        article=(NOW-timedelta(hours=2)).isoformat()
    elif scenario=="wrong_identifier":
        detail["identifier"]={"value":"123"}
    elif scenario=="hybrid":
        detail["jobLocationType"]="HYBRID"
    elif scenario=="other_country":
        detail["applicantLocationRequirements"]={"@type":"Country","name":"Poland"}
    elif scenario=="no_anchor":
        extra=""
    elif scenario=="hidden_anchor":
        extra=f"<template>{ANCHOR}</template>"
    elif scenario=="competing_anchor":
        extra+=f'<a href="{APPLY.replace(POST,"999")}">Apply elsewhere</a>'
    calls=[]

    def handler(request):
        assert request.method=="GET"
        calls.append(str(request.url))
        if str(request.url)==URL:
            return page(detail,published=article,extra=extra)
        assert str(request.url)==APPLY
        if scenario=="closed_form":
            return httpx.Response(410)
        if scenario=="wrong_slug_redirect":
            return httpx.Response(302,headers={"location":APPLY.replace("software-engineer","different-slug")})
        return httpx.Response(200,text="<script>hydrate()</script>" if scenario=="js_only_form" else FORM,
                              headers={"content-type":"text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=_route(repo,client,tmp_path/"review.csv",brief=brief,region=region,country=country,
                      enabled=scenario!="disabled",cap=1 if scenario=="budget" else 3)
    assert result["employer_requests_sent"]==len(calls)==requests
    assert result["selected_for_review"]==selected
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]==selected
    if selected:
        request=_batch(repo).request
        proof=request.employer_publication_proofs[0]
        assert isinstance(proof,TeamtailorPublicationProof)
        assert proof.published_at==datetime.fromisoformat(detail["datePosted"])
        assert proof.modified_at==NOW and proof.application_url==APPLY
        missing=DailyBatchRequest.model_validate({**request.model_dump(),
                    "idempotency_key":"legacy-no-proof","employer_publication_proofs":None})
        assert prepare_daily_batch(repository=repo,request=missing).selected_count==0


def _positive_handler(request):
    assert str(request.url) in {URL,APPLY}
    return page(extra=ANCHOR) if str(request.url)==URL else httpx.Response(
        200,text=FORM,headers={"content-type":"text/html"},
    )


def _final_repeat(repository):
    from test_daily_batch import FakeSheets

    # Actual isolated shared receipt; use non-paired disposable destination.
    destination=sheet_destination("example123","Sheet1")
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        result=_route(repository,client,destination)
    assert result["selected_for_review"]==1
    batch=_batch(repository)
    fake=FakeSheets()
    fake.uncertain=True
    done=finalize_daily_batch(repository=repository,batch_id=batch.batch_id,sheets_gateway=fake)
    assert done.status=="failed" and fake.append_calls==1 and len(fake.values)==2
    again=finalize_daily_batch(repository=repository,batch_id=batch.batch_id,sheets_gateway=fake)
    assert again.status=="delivered" and fake.append_calls==1 and len(fake.values)==2
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        repeat=_route(repository,client,destination,key="another-attempt")
    assert repeat["selected_for_review"]==0 and repeat["employer_requests_sent"]==1


def test_teamtailor_final_and_history_repeat(repo):  # noqa: F811
    _final_repeat(repo)


def test_real_normal_runner_prepares_trusted_teamtailor_proof(repo,tmp_path):  # noqa: F811
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    DailyBatchStore(repo)
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        status, count, job, proof=verify_teamtailor_publication(
            _lead(),BRIEF,now=NOW,client=client,repository=repo,
            authorized_boards=frozenset({BOARD}),remaining_requests=2,
        )
    assert status=="employer_publication_verified" and count==2
    assert stage_teamtailor_publication(repo,job,BRIEF,proof,now=NOW)
    config=LiveRunnerConfig(
        plan_path=tmp_path/"unused.json",database_path=tmp_path/"unused.sqlite",
        csv_path=tmp_path/"unused.csv",reports_dir=tmp_path/"reports",
        spreadsheet_id=None,sheet_tab=None,quota=5,interval_seconds=3600,timezone="UTC",
        auto_release=False,allow_partial=False,run_once=True,source_before_delivery=False,validation_only=True,
    )
    outcome=run_once(
        config,repository=repo,brief_override=BRIEF,plan_id_override="fixture-plan",
        brief_revision_id_override="revision",brief_sha256_override="a"*64,
        recent_inventory_snapshot=load_recent_inventory_snapshot(repository=repo,evaluated_at=NOW),
        employer_publication_proofs=(proof,),
    )
    assert outcome["action"]=="validated" and outcome["selected_count"]==1
    assert _batch(repo).request.employer_publication_proofs==(proof,)
    assert not config.csv_path.exists()


@pytest.mark.parametrize("scenario",["copy","known_edit","changed_date","closed"])
def test_known_teamtailor_history_holds_before_form(repo,tmp_path,scenario):  # noqa: F811
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        first=_route(repo,client,tmp_path/"first.csv")
    assert first["selected_for_review"]==1
    detail=dict(DETAIL)
    if scenario=="copy":
        with repo.connect() as c:
            old=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()[0])
        copy_id="999"
        copy_url=URL.replace(POST,copy_id)
        old_copy=Job.model_validate({**old.model_dump(mode="json"),"id":"copy","source_job_id":copy_id,
            "job_url":copy_url,"canonical_url":copy_url,"apply_url":copy_url+"/applications/new",
            "raw_metadata":{**old.raw_metadata,"provider_posting_id":copy_id}})
        repo.upsert_job(old_copy)
    elif scenario=="known_edit":
        detail["description"]+="<p>Changed</p>"
    elif scenario=="changed_date":
        detail["datePosted"]=(NOW-timedelta(minutes=30)).isoformat()
    elif scenario=="closed":
        with repo.connect() as c:
            c.execute("UPDATE jobs SET lifecycle='closed' WHERE source='teamtailor'")

    def handler(request):
        assert str(request.url)==URL
        return page(detail,published=detail["datePosted"],extra=ANCHOR)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=_route(repo,client,tmp_path/"second.csv",key="second")
    assert result["selected_for_review"]==0 and result["employer_requests_sent"]==1


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="requires native GitHub-CI PostgreSQL")
def test_native_teamtailor_final_repeat(migration_database,monkeypatch):
    from job_scout.storage import daily_batches
    from job_scout.storage.postgres import PostgresRepository

    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches,"datetime",Frozen)
    _final_repeat(PostgresRepository(migration_database,initialized_only=True))


def test_actual_teamtailor_late_copy_blocks_shared_final_append(repo,tmp_path):  # noqa: F811
    from test_daily_batch import FakeSheets

    destination=sheet_destination("example123","Sheet1")
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        first=_route(repo,client,destination)
    assert first["selected_for_review"]==1
    batch=_batch(repo)
    with repo.connect() as c:
        old=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()[0])
    copy_id="998"
    copy_url=URL.replace(POST,copy_id)
    copied=Job.model_validate({**old.model_dump(mode="json"),"id":"late-copy","source_job_id":copy_id,
        "job_url":copy_url,"canonical_url":copy_url,"apply_url":copy_url+"/applications/new",
        "raw_metadata":{**old.raw_metadata,"provider_posting_id":copy_id}})
    repo.upsert_job(copied)
    fake=FakeSheets()
    result=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=fake)
    assert result.status=="failed" and fake.append_calls==0


def _registered_recovery(repository, tmp_path):
    from test_job34_paired_delivery import Sheet, destination

    from job_scout.delivery_profiles import ClientDeliveryProfileStore
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    gateway=Sheet("teamtailor-proof")
    dest=destination(repository,BRIEF.client_id,gateway)
    DailyBatchStore(repository)
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        status,count,job,proof=verify_teamtailor_publication(
            _lead(),BRIEF,now=NOW,client=client,repository=repository,
            authorized_boards=frozenset({BOARD}),remaining_requests=2,
        )
    assert status=="employer_publication_verified" and count==2
    assert stage_teamtailor_publication(repository,job,BRIEF,proof,now=NOW)
    ClientDeliveryProfileStore(repository).upsert(
        client_id=BRIEF.client_id,destination_id=dest.destination_id,sourcing_plan_id="fixture-plan",
        daily_quota=5,timezone="UTC",status="active",delivery_mode="review",
    )
    config=LiveRunnerConfig(
        plan_path=tmp_path/"unused.json",database_path=tmp_path/"unused.sqlite",
        csv_path=tmp_path/"unused.csv",reports_dir=tmp_path/"reports",
        spreadsheet_id=None,sheet_tab=None,quota=5,interval_seconds=3600,timezone="UTC",
        auto_release=False,allow_partial=False,run_once=True,source_before_delivery=False,
        destination_id=dest.destination_id,profile_managed=True,
    )
    outcome=run_once(
        config,repository=repository,brief_override=BRIEF,plan_id_override="fixture-plan",
        brief_revision_id_override="revision",brief_sha256_override="a"*64,
        recent_inventory_snapshot=load_recent_inventory_snapshot(repository=repository,evaluated_at=NOW),
        employer_publication_proofs=(proof,),
    )
    assert outcome["action"]=="prepared" and outcome["selected_count"]==1
    prepared=DailyBatchStore(repository).get(outcome["batch_id"])
    assert prepared.request.employer_publication_proofs==(proof,)
    assert len(gateway.values)==1
    gateway.uncertain=True
    lost=finalize_daily_batch(repository=repository,batch_id=prepared.batch_id,sheets_gateway=gateway)
    assert lost.status=="failed" and gateway.append_calls==1
    recovered=finalize_daily_batch(repository=repository,batch_id=prepared.batch_id,sheets_gateway=gateway)
    assert recovered.status=="delivered" and gateway.append_calls==1 and len(gateway.values)==2


def test_teamtailor_registered_normal_runner_lost_reply(repo,tmp_path):  # noqa: F811
    _registered_recovery(repo,tmp_path)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="requires native GitHub-CI PostgreSQL")
def test_native_teamtailor_registered_runner_lost_reply(migration_database,monkeypatch,tmp_path):
    from job_scout.storage import daily_batches
    from job_scout.storage.postgres import PostgresRepository

    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches,"datetime",Frozen)
    _registered_recovery(PostgresRepository(migration_database,initialized_only=True),tmp_path)
