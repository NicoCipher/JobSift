"""The shared discovery title prefilter must not exclude a configured matcher hit."""
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, US_BRIEF
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_optional_exact_publication import FORM
from test_personio_private_review import APPLY, BOARD, PAGE, POST, record, response
from test_workable_private_review import KEY

from job_scout import headcountlabs, personio_private_review, source_discovery
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import Job, MatchDecision
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize("eu",[False,True])
@pytest.mark.parametrize("board_only",[False,True])
@pytest.mark.parametrize("scenario",["good","management","stale","wrong_role"])
def test_personio_normalized_title_reaches_shared_matching(repo,monkeypatch,tmp_path,eu,board_only,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=7 if board_only else 4,eu=eu)
    country = "DE" if eu else "US"
    if eu:
        brief=_europe_rehearsal_brief(brief,["DE"]).model_copy(update={"client_id":grant.client_id})
        profile=ClientDeliveryProfileStore(repo).get(grant.client_id,dest.destination_id)
        managed=OperatorClientStore(repo).upsert(client_id=grant.client_id,display_name="Fixture",
            destination_id=dest.destination_id,destination_name="Fixture",sourcing_plan_id=profile.sourcing_plan_id,brief=brief)
        grant=replace(grant,brief_sha256=managed.brief_sha256)
    grant=replace(grant,provider_boards=(("personio",frozenset({BOARD})),),board_discovery_enabled=board_only)
    monkeypatch.setattr(personio_private_review,"PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({BOARD}))
    title={"good":"Senior Full-Stack Engineer","management":"Full-Stack Engineer Manager",
           "stale":"Senior Full-Stack Engineer","wrong_role":"Senior Graphic-Design Engineer"}[scenario]
    indexed=record(country=country)
    indexed["title"]["value"]=title
    feed=f"https://{BOARD}/xml?language=en"
    calls=[]
    def respond(req):
        calls.append(str(req.url))
        assert req.method=="GET"
        if str(req.url)==feed:
            assert board_only
            return httpx.Response(200,text=f"<workzag-jobs><position><id>{POST}</id><name>{title}</name></position></workzag-jobs>")
        if str(req.url)==PAGE:
            return response(age=73 if scenario=="stale" else 1,country=country,
                            detail_change={"title":title},change=lambda model:model["job"].update(name=title))
        if str(req.url)==APPLY:
            assert scenario=="good"
            return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0 if board_only else 1})
        assert not board_only
        return httpx.Response(200,json={"data":[indexed],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=None if eu else brief,delay_seconds=0,clock=lambda:NOW)
    result=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=28 if board_only else 16,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    expected=1 if scenario=="good" else 0
    assert result["headcountlabs"]["personio_publication_prepared"]==expected, calls
    employer_calls=[url for url in calls if BOARD in url]
    expected_calls=([feed] if board_only else [])+([] if scenario=="wrong_role" else [PAGE])
    if expected:
        expected_calls.append(APPLY)
    assert employer_calls==expected_calls and len(employer_calls)<=grant.max_requests
    assert sheet.append_calls==0
    if expected:
        independent=SQLiteRepository(repo.path,initialized_only=True) if not repo.remote_url else repo
        batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==1 and batch.request.employer_publication_proofs[0].source=="personio"
        with independent.connect() as c:
            row=c.execute("SELECT payload_json FROM jobs WHERE source='personio'").fetchone()
        job=Job.model_validate_json(row["payload_json"])
        assert job.title==title and match_job(job,brief).decision is MatchDecision.STRONG_MATCH
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
    else:
        assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None


@pytest.mark.parametrize("title",["Senior Full-Stack Engineer","Senior Software\u2011Engineer","Senior Web  Developer"])
def test_authoritative_configured_normalization_is_used_in_prefilter(title):
    from job_scout.normalization.core import normalize_title
    assert any(normalize_title(role) in normalize_title(title) for role in US_BRIEF.target_roles)
    assert headcountlabs._record_matches_title(title,US_BRIEF)


@pytest.mark.parametrize("title",["Graphic Designer","Senior Accountant","Human Resources Manager"])
def test_prefilter_does_not_add_unconfigured_title_stems(title):
    assert not headcountlabs._record_matches_title(title,US_BRIEF)
