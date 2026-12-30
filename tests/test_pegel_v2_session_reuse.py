"""Existing Pegel and YubHub fixture sessions on one V2 quota writer."""
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief
from test_shared_quota_v2_fixture import EGRESS, NOW, _seed_fixture

from job_scout.free_job_indexes import fetch_yubhub
from job_scout.headcountlabs_verify import DirectVerificationRunState
from job_scout.pegel_admitted_fixture import collect_admitted_pegel_fixture_page
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.shared_index_quota import QuotaDenial
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.yubhub_fixture_session import (
    TrustedYubHubFixtureEvidence,
    YubHubFixturePage,
    YubHubFixtureSession,
)


def test_actual_two_fixture_sources_reuse_v2_with_distinct_hcl_ledger_control(tmp_path):
    guard,store,_,authority,_ = _seed_fixture(tmp_path,records=4,requests=4)
    hcl=ProposedSource.HEADCOUNT
    known=guard.reserve(authority.scope,ordinal=1,source=hcl,max_records=1,
        floor=authority.floor,egress_scope_sha256=EGRESS[hcl])
    # Typed ledger control only: no Headcount HTTP call or V2 HCL session here.
    assert known and guard.settle(known,actual_records=1,floor=authority.floor,egress_scope_sha256=EGRESS[hcl])
    pegel=ProposedSource.PEGEL
    evidence=TrustedPegelFixtureEvidence("pegel",EGRESS[pegel],authority.scope,NOW,authority.floor,2,("berlin",))
    with pytest.raises(ValueError,match="authority"):
        PegelFixtureSession(guard,replace(evidence,egress_scope_sha256=EGRESS[ProposedSource.YUBHUB]))
    assert guard.diagnostics()["pegel_requests"]==0
    session=PegelFixtureSession(guard,evidence)
    url="https://job-boards.greenhouse.io/v2-fictional-board/jobs/101"
    candidate=candidate_from_url(url)
    store.observe_candidate(**candidate,discovery_source="fixture-reviewed",crawl_id="synthetic",query_id="fixture",
                            captured_at="20261225084300",discovered_url=url,observed_at=NOW)
    store.record_health(target_identity=candidate["target_identity"],checked_at=NOW,result={
        "classification":"active","request_count":1,"http_status":200,"current_postings":1,
        "inventory_exact":True,"error":None})
    approved={target.target_identity:target.company_hint for target in store.admitted_targets(now=NOW)}
    index_calls,employer_calls,yub_calls=[],[],[]
    def index(request):
        index_calls.append(request.method)
        assert guard.diagnostics()["pegel_pending"]==2
        row={"id":"synthetic-pegel","title":"Software Engineer","company":{"name":"Fixture"},
             "status":"active","remoteModeTier":"remote-only","atsUrl":url,
             "pegelUrl":"https://pegel.berlin/jobs/synthetic-pegel"}
        return httpx.Response(200,json={"data":[row],"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":2,"totalCount":1,"totalPages":1}})
    def employer(request):
        employer_calls.append(request.method)
        assert guard.diagnostics()["pegel_pending"]==0 and guard.diagnostics()["pegel_confirmed"]==1
        return httpx.Response(200,json={"id":101,"title":"Software Engineer","absolute_url":url,
            "location":{"name":"Remote, Germany"},"content":"Remote engineering role. Develop software APIs.",
            "first_published":(NOW-timedelta(hours=6)).isoformat()})
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        routed=collect_admitted_pegel_fixture_page(repository=store.repository,brief=_eu_brief(),now=NOW,
            index_client=i,employer_client=e,session=session,approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),max_records=2,remaining_requests=1,enabled=True)
    assert routed["persisted_jobs"]==1 and len(index_calls)==len(employer_calls)==1
    yub=ProposedSource.YUBHUB
    query={"q":"software engineer","country":"US","arrangement":"remote"}
    ys=YubHubFixtureSession(guard,TrustedYubHubFixtureEvidence(yub,EGRESS[yub],3,
         (YubHubFixturePage("us","/search",tuple(query.items())),)))
    def yub_index(request):
        yub_calls.append(request.method)
        assert guard.diagnostics()["yub_pending"]==2
        return httpx.Response(200,json={"data":{"jobs":[{}]}})
    with httpx.Client(transport=httpx.MockTransport(yub_index),trust_env=False) as client:
        result=fetch_yubhub(client,store=store,now=NOW,enabled=True,facets=(),searches=(("us",query),),
            max_records=2,max_requests=1,fixture_session=ys)
    assert result.raw_rows==1 and yub_calls==["GET"]
    state=guard.diagnostics()
    assert (state["hcl_confirmed"],state["pegel_confirmed"],state["yub_confirmed"])==(1,1,1)
    assert state["conservative_records"]==3 and state["conservative_requests"]==4
    assert state["hcl_pending"]==state["pegel_pending"]==state["yub_pending"]==0
    assert not state["admission_authority"]
    assert guard.reserve(authority.scope,ordinal=4,source=pegel,max_records=1,
        floor=authority.floor,egress_scope_sha256=EGRESS[pegel]) is None
    assert guard.last_denial is QuotaDenial.RUN_REQUEST_CAP
