"""Precise employer publication plus actual-form-shaped fixture, not live proof."""
import gzip
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_breezy_private_review import BOARD as BREEZY_BOARD
from test_breezy_private_review import DETAIL as BREEZY_DETAIL
from test_breezy_private_review import POST as BREEZY_POST
from test_breezy_private_review import URL as BREEZY_URL
from test_breezy_private_review import page as breezy_page
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_personio_private_review import APPLY as PERSONIO_APPLY
from test_personio_private_review import BOARD as PERSONIO_BOARD
from test_personio_private_review import PAGE as PERSONIO_URL
from test_personio_private_review import record as personio_record
from test_personio_private_review import response as personio_page
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_workable_private_review import KEY

from job_scout import (
    breezy_private_review,
    headcountlabs,
    personio_private_review,
    source_discovery,
)
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

FORM='<form method="post"><input type="email"><input name="resume" type="file"><button type="submit">Submit</button></form>'
BREEZY_APPLY=BREEZY_URL+"/apply"


@pytest.mark.parametrize("board_only",[False,True])
@pytest.mark.parametrize("provider,scenario",[("personio","good"),("personio","cutoff"),("personio","stale"),("personio","date_conflict"),("personio","wrong_form"),("personio","closed"),
    ("breezy","good"),("breezy","gzip_negotiated"),("breezy","gzip_ignored"),("breezy","cutoff"),("breezy","undated"),("breezy","stale"),("breezy","hidden_form"),("breezy","closed"),("breezy","canonical_conflict"),("breezy","canonical_match"),
    *[("breezy",scenario) for scenario in ("tracked","tracked_stale","tracked_closed","tracked_hidden",
        "tracked_no_identifier","tracked_wrong_identifier","tracked_no_canonical","tracked_canonical_conflict","tracked_unknown_query",
        "tracked_duplicate","tracked_encoded","tracked_relative","tracked_foreign","tracked_base")]])
def test_discovery_scoped_provider_exact_proof(repo,monkeypatch,tmp_path,provider,scenario,board_only,eu=False):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=7 if board_only else 4,eu=eu)
    country = "DE" if eu and provider=="personio" else "PL" if eu else "US"
    if country=="DE":
        brief=_europe_rehearsal_brief(brief,["DE"]).model_copy(update={"client_id":grant.client_id})
        profile=ClientDeliveryProfileStore(repo).get(grant.client_id,dest.destination_id)
        managed=OperatorClientStore(repo).upsert(client_id=grant.client_id,display_name="Fixture",
            destination_id=dest.destination_id,destination_name="Fixture",sourcing_plan_id=profile.sourcing_plan_id,brief=brief)
        grant=replace(grant,brief_sha256=managed.brief_sha256)
    if provider=="personio":
        board,url,apply=PERSONIO_BOARD,PERSONIO_URL,PERSONIO_APPLY
        record=personio_record(country=country)
        monkeypatch.setattr(personio_private_review,"PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({board}))
    else:
        board,url,apply=BREEZY_BOARD,BREEZY_URL,BREEZY_APPLY
        record=_hcl_record("breezy-scoped",url,"breezy",country=country,source_posting_id=BREEZY_POST)
        record["postings"][0]["application_url"]["value"]=apply
        monkeypatch.setattr(breezy_private_review,"BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({board}))
    grant=replace(grant,provider_boards=((provider,frozenset({board})),),board_discovery_enabled=board_only)
    feed=f"https://{board}/xml?language=en" if provider=="personio" else f"https://{board}.breezy.hr/json"
    calls=[]
    def respond(req):
        calls.append(str(req.url)); assert req.method=="GET"
        if str(req.url)==feed:
            assert board_only
            if provider=="personio":
                return httpx.Response(200,text="<workzag-jobs><position><id>1234567</id><name>Senior Software Engineer</name></position></workzag-jobs>")
            return httpx.Response(200,json=[{"id":BREEZY_POST,"friendly_id":BREEZY_POST+"-software-engineer",
                "name":"Senior Software Engineer","locations":[{"is_remote":True}],"published_date":"2026-12-01T10:00:00Z"}])
        if str(req.url)==url:
            if provider=="personio":
                change={"datePosted":"1900-01-01"} if scenario=="date_conflict" else None
                if scenario in {"german_remote","german_negative","german_hybrid","german_question"}:
                    phrase="Die Vollzeit-Anstellung ist ab sofort, remote aus ganz Deutschland verfügbar."
                    if scenario=="german_negative":phrase=phrase.replace("remote", "nicht remote")
                    if scenario=="german_hybrid":phrase+=" Es besteht Präsenzpflicht im Büro."
                    if scenario=="german_question":phrase=phrase.removesuffix(".")+"? Nein."
                    change={"description":"Develop software applications. "+phrase+" All meetings virtual."}
                return personio_page(age=73 if scenario=="stale" else 72 if scenario=="cutoff" else 1,
                                     detail_change=change,country=country)
            detail={**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},
                    "jobLocation":{"address":{"addressCountry":country}},
                    "applicantLocationRequirements":{"@type":"Country","name":"Poland" if eu else "United States"}}
            if scenario=="stale":detail["datePosted"]=(NOW-timedelta(hours=73)).isoformat()
            if scenario=="cutoff":detail["datePosted"]=(NOW-timedelta(hours=72)).isoformat()
            if scenario=="undated":detail.pop("datePosted")
            if scenario.startswith("tracked"):
                detail["url"] = url + "?source=jobfair"
                if scenario=="tracked_stale":detail["datePosted"]=(NOW-timedelta(hours=73)).isoformat()
                if scenario=="tracked_no_identifier":detail.pop("identifier",None)
                if scenario=="tracked_wrong_identifier":detail["identifier"]={"value":"ffffffffffff"}
                if scenario=="tracked_unknown_query":detail["url"]=url+"?other=jobfair"
                if scenario=="tracked_duplicate":detail["url"]=url+"?source=jobfair&source=other"
                if scenario=="tracked_encoded":detail["url"]=url+"?source=%6aobfair"
                if scenario=="tracked_relative":detail["url"]=url.split(".hr",1)[1]+"?source=jobfair"
                if scenario=="tracked_foreign":detail["url"]=url.replace(BREEZY_BOARD,"foreign-fixture")+"?source=jobfair"
            response=breezy_page(detail,link=apply)
            if scenario.startswith("tracked") and scenario!="tracked_no_canonical":
                canonical=url+"-contradiction" if scenario=="tracked_canonical_conflict" else url
                response=httpx.Response(200,text=response.text+f'<link rel="canonical" href="{canonical}">'+('<base href="https://foreign.example/">' if scenario=="tracked_base" else ''),headers={"content-type":"text/html"})
            if scenario in {"canonical_conflict","canonical_match"}:
                canonical = url if scenario=="canonical_match" else url+"-contradiction"
                response=httpx.Response(200,text=response.text+f'<link rel="CANONICAL alternate" href="{canonical}">',headers={"content-type":"text/html"})
            if scenario=="gzip_ignored" or scenario=="gzip_negotiated" and req.headers.get("Accept-Encoding")!="identity":
                return httpx.Response(200,content=gzip.compress(response.content),headers={"content-type":"text/html","content-encoding":"gzip"})
            return response
        if str(req.url)==apply:
            if scenario in {"closed","tracked_closed"}:return httpx.Response(410)
            markup=FORM
            if scenario=="wrong_form":markup=FORM.replace('method="post"','action="/job/99999/apply?language=en" method="post"')
            if scenario in {"hidden_form","tracked_hidden"}:markup='<div hidden>'+FORM+'</div>'
            return httpx.Response(200,text=markup,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0 if board_only else 1})
        assert not board_only
        return httpx.Response(200,json={"data":[record],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=None if eu else brief,delay_seconds=0,clock=lambda:NOW)
    result=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=28 if board_only else 16,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    expected=1 if scenario in {"good","cutoff","gzip_negotiated","german_remote","canonical_match","tracked"} else 0
    assert result["headcountlabs"][f"{provider}_publication_prepared"]==expected, calls
    assert sheet.append_calls==0
    if provider=="breezy" and scenario.startswith("tracked"):
        assert not any("?source=" in exact for exact in calls)
    if expected:
        assert [x for x in calls if url.split('/')[2] in x]==([feed] if board_only else [])+[url,apply]
        independent=SQLiteRepository(repo.path,initialized_only=True) if not repo.remote_url else repo
        batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==1 and batch.request.employer_publication_proofs[0].source==provider
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
    else:
        assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None
        if scenario.startswith("tracked"):
            assert (apply in calls)==(scenario in {"tracked_closed","tracked_hidden"})
        if scenario in {"stale","date_conflict","undated","gzip_ignored","canonical_conflict","german_negative","german_hybrid","german_question"}:assert apply not in calls


@pytest.mark.parametrize("provider",["personio","breezy"])
@pytest.mark.parametrize("board_only",[False,True])
def test_europe_optional_exact_publication(repo,monkeypatch,tmp_path,provider,board_only):  # noqa: F811
    test_discovery_scoped_provider_exact_proof(repo,monkeypatch,tmp_path,provider,"good",board_only,eu=True)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",reason="native disposable CI PostgreSQL only")
@pytest.mark.parametrize("provider",["personio","breezy"])
def test_native_optional_page_proof(repo,migration_database,monkeypatch,tmp_path,provider):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    actual=PostgresRepository(migration_database,initialized_only=True)
    test_discovery_scoped_provider_exact_proof(actual,monkeypatch,tmp_path,provider,"good",True)


def test_personio_company_alias_holds_across_de_and_com(repo,monkeypatch,tmp_path):  # noqa: F811
    from job_scout.domain.models import Job
    from job_scout.exact_optional_publication import optional_page_history_hold

    test_discovery_scoped_provider_exact_proof(repo,monkeypatch,tmp_path,"personio","good",True)
    with repo.connect() as c:
        row=c.execute("SELECT payload_json FROM jobs WHERE source='personio'").fetchone()
        job=Job.model_validate_json(row["payload_json"])
        other=job.source_board_id.replace(".de",".com")
        alias=Job.model_validate(job.model_dump()|{"id":"personio-other-origin", "source_board_id":other,
            "job_url":str(job.job_url).replace(job.source_board_id,other),"canonical_url":str(job.canonical_url).replace(job.source_board_id,other),
            "apply_url":str(job.apply_url).replace(job.source_board_id,other),
            "raw_metadata":{**job.raw_metadata,"board":other}})
        assert optional_page_history_hold(c,alias)


@pytest.mark.parametrize("scenario",["german_remote","german_negative","german_hybrid","german_question"])
@pytest.mark.parametrize("board_only",[False,True])
def test_personio_explicit_german_remote_scope(repo,monkeypatch,tmp_path,scenario,board_only):  # noqa: F811
    test_discovery_scoped_provider_exact_proof(repo,monkeypatch,tmp_path,"personio",scenario,board_only,eu=True)
