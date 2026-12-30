"""Actual existing source session → same admitted core commit, no live authority."""
import json
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief
from test_headcountlabs_verify import _hcl_record
from test_pegel_fixture_session import NOW

from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_verified_leads,
)
from job_scout.pegel_admitted_fixture import collect_admitted_pegel_fixture_page
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.shared_index_session import scheduled_scope_id
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SourceDiscoveryStore

URL = "https://job-boards.greenhouse.io/fictional-board/jobs/101"


def _authority(tmp_path):
    repo = create_repository(tmp_path / "fictional.sqlite")
    store = SourceDiscoveryStore(repo)
    guard = SharedIndexQuota(store, clock=lambda: NOW)
    scope = RunScope(scheduled_scope_id(NOW), record_cap=4, request_cap=3)
    floor = ProviderFloor(NOW.date().isoformat(), NOW.strftime("%Y-%m"), 0, 0)
    initial = guard.reserve(scope, ordinal=0, source="headcountlabs", max_records=0,
                            floor=floor, bootstrap=True, require_bootstrapped=True)
    assert initial and guard.settle(initial, actual_records=0, floor=floor)
    # Existing typed synthetic HCL debit is not a real HCL API observation.
    permit = guard.reserve(scope, ordinal=1, source="headcountlabs", max_records=1,
                           floor=floor, require_bootstrapped=True)
    assert permit and guard.settle(permit, actual_records=1, floor=floor)
    candidate = candidate_from_url(URL)
    store.observe_candidate(**candidate,discovery_source="fixture-reviewed",crawl_id="synthetic",
        query_id="fixture",captured_at="20261225084300",discovered_url=URL,observed_at=NOW)
    store.record_health(target_identity=candidate["target_identity"],checked_at=NOW,result={
        "classification":"active","request_count":1,"http_status":200,"current_postings":2,
        "inventory_exact":True,"error":None})
    approved = {target.target_identity: target.company_hint for target in store.admitted_targets(now=NOW)}
    assert len(approved)==1 and all(approved.values())
    session = PegelFixtureSession(guard,TrustedPegelFixtureEvidence("pegel","1"*64,scope,NOW,floor,2,("berlin",)))
    return repo, guard, approved, session


def test_existing_hcl_and_reserved_pegel_reuse_one_writer_and_employer_cache(tmp_path):
    repo, guard, approved, session = _authority(tmp_path)
    brief, state = _eu_brief(), DirectVerificationRunState()
    hcl = extract_headcountlabs_lead(_hcl_record("synthetic-hcl",URL,"greenhouse",country="DE"),
                                     region="europe",allowed_countries={"DE"},brief=brief)
    index_calls, employer_calls = [], []
    def index(request):
        index_calls.append(request.method)
        assert request.url.params["pageSize"] == "3" and guard.diagnostics()["pegel_pending"] == 3
        urls = (URL, URL.replace("101", "102"), URL.replace("fictional-board", "unadmitted-fixture"))
        rows = [{"id":f"synthetic-{n}","title":"Software Engineer","company":{"name":"Index Hint"},
                 "status":"active","remoteModeTier":"remote-only","atsUrl":url,
                 "pegelUrl":f"https://pegel.berlin/jobs/synthetic-{n}"} for n,url in enumerate(urls)]
        return httpx.Response(200,json={"data":rows,"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":3,"totalCount":3,"totalPages":1}})
    def employer(request):
        assert request.url.path.startswith("/v1/boards/fictional-board/jobs/")
        ident = request.url.path.split("/")[-1]
        employer_calls.append(ident)
        if ident == "102":
            assert guard.diagnostics()["pegel_pending"] == 0 and guard.diagnostics()["pegel_confirmed"] == 3
        return httpx.Response(200,json={"id":int(ident),"title":"Software Engineer","location":{"name":"Remote, Germany"},
            "absolute_url":URL.replace("101",ident),"content":"<p>Remote engineering role. Build backend software APIs.</p>",
            "first_published":(NOW-timedelta(hours=6)).isoformat()})
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        first = persist_admitted_verified_leads([hcl],repository=repo,brief=brief,now=NOW,client=e,
            approved_companies=approved,direct_verification_state=state)
        assert first["persisted_jobs"]==first["employer_requests_sent"]==1, first
        arguments = {"repository":repo,"brief":brief,"now":NOW,"index_client":i,"employer_client":e,"session":session,
            "approved_companies":approved,"direct_verification_state":state,"max_records":3,"remaining_requests":1}
        assert collect_admitted_pegel_fixture_page(**arguments)["status"]=="authority_held"
        result = collect_admitted_pegel_fixture_page(**arguments,enabled=True)
        assert collect_admitted_pegel_fixture_page(**arguments,enabled=True)["status"]=="authority_held"
    assert employer_calls==["101","102"] and index_calls==["GET"]
    assert result["status"]=="fixture_routed" and result["raw_records"]==3
    assert result["persisted_jobs"]==result["employer_requests_sent"]==result["duplicate_leads"]==result["deferred_unadmitted"]==1
    diagnostics=guard.diagnostics()
    assert diagnostics["hcl_confirmed"]==1 and diagnostics["pegel_confirmed"]==3
    assert not diagnostics["admission_authority"]
    with repo.connect() as connection:
        saved=connection.execute("SELECT source_job_id,payload_json FROM jobs ORDER BY source_job_id").fetchall()
    assert [item["source_job_id"] for item in saved]==["101","102"]
    assert "headcountlabs_discovery" in saved[0]["payload_json"]
    assert "headcountlabs_discovery" not in saved[1]["payload_json"]
    metadata = json.loads(saved[1]["payload_json"])["raw_metadata"]
    assert metadata["free_index_discovery"]["index_source"]=="pegel"


@pytest.mark.parametrize("scenario",["unknown","real_client","wrong_clock"])
def test_no_route_without_known_source_settlement(tmp_path,scenario):
    repo,guard,approved,session=_authority(tmp_path)
    calls=[]
    def index(request):
        calls.append(request.method)
        return httpx.Response(200,json={"unusable":True})
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("employer GET")),trust_env=False) as e,
          httpx.Client(trust_env=False) as real):
        result=collect_admitted_pegel_fixture_page(repository=repo,brief=_eu_brief(),
            now=NOW+timedelta(seconds=1) if scenario=="wrong_clock" else NOW,
            index_client=real if scenario=="real_client" else i,employer_client=e,session=session,
            approved_companies=approved,direct_verification_state=DirectVerificationRunState(),max_records=3,
            remaining_requests=1,enabled=True)
    assert result["persisted_jobs"]==result["employer_requests_sent"]==0
    assert calls==(["GET"] if scenario=="unknown" else [])
    assert guard.diagnostics()["pegel_pending"]==(3 if scenario=="unknown" else 0)
