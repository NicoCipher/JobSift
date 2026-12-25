"""Combined exact employer route using existing writer, no live authority."""
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record

from job_scout.free_job_indexes import normalize_yubhub_row
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import (
    DirectVerificationRunState,
    persist_admitted_free_index_core_leads,
    persist_admitted_verified_leads,
)
from job_scout.storage.factory import create_repository

URL = "https://job-boards.greenhouse.io/acme/jobs/123"


def yub(url=URL, *, region="us", record_id="fictional-origin"):
    return normalize_yubhub_row({
        "id":record_id,"title":"Software Engineer","company":"Untrusted index label",
        "location":"Remote, Germany" if region=="europe" else "Remote, United States",
        "work_arrangement":"remote","source_url":url,"enriched_at":int(NOW.timestamp()*1000),
    },region=region,feed_url="https://api.yubhub.co/search")


def hcl():
    return extract_headcountlabs_lead(
        _hcl_record("same-fixture",URL,"greenhouse"),region="us",allowed_countries={"US"},brief=US_BRIEF,
    )


def detail(job_id, *, country="United States", hours=6):
    return httpx.Response(200,json={"id":job_id,"title":"Software Engineer",
        "absolute_url":f"https://job-boards.greenhouse.io/acme/jobs/{job_id}",
        "location":{"name":f"Remote, {country}"},"content":"<p>Develop backend software engineering APIs.</p>",
        "first_published":(NOW-timedelta(hours=hours)).isoformat()})


def invoke(leads, repo, client, state, *, brief=US_BRIEF, now=NOW, remaining=2, enabled=True):
    return persist_admitted_free_index_core_leads(leads,repository=repo,brief=brief,now=now,
        client=client,approved_companies={"greenhouse:acme":"Admitted Fixture"},
        direct_verification_state=state,remaining_requests=remaining,expected_source="yubhub",enabled=enabled)


def test_combined_hcl_yub_dedupe_shared_remaining_and_provenance(tmp_path):
    repo=create_repository(tmp_path/"synthetic.sqlite")
    state=DirectVerificationRunState()
    calls=[]
    def employer(request):
        calls.append(str(request.url))
        return detail(int(request.url.path.split("/")[-1]))
    with httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as client:
        first=persist_admitted_verified_leads([hcl()],repository=repo,brief=US_BRIEF,now=NOW,
            client=client,approved_companies={"greenhouse:acme":"Admitted Fixture"},
            direct_verification_state=state)
        assert first["persisted_jobs"]==first["employer_requests_sent"]==1
        result=invoke([yub(),yub(URL.replace("123","124")),yub(URL.replace("acme","unadmitted")),
            yub(URL.replace("123","125"))],repo,client,state,remaining=1)
    assert len(calls)==2 and result["employer_requests_sent"]==1
    assert result["persisted_jobs"]==1 and result["duplicate_leads"]==result["deferred_unadmitted"]==result["retry_required"]==1
    with repo.connect() as connection:
        saved=connection.execute("SELECT source_job_id,payload_json FROM jobs ORDER BY source_job_id").fetchall()
    assert len(saved)==2
    assert "headcountlabs_discovery" in saved[0]["payload_json"]
    assert "free_index_discovery" in saved[1]["payload_json"]
    assert "yubhub" in saved[1]["payload_json"] and "headcountlabs_discovery" not in saved[1]["payload_json"]
    assert "fictional-origin" in saved[1]["payload_json"]


@pytest.mark.parametrize("case",["fresh","stale","newer_closed"])
def test_shared_cache_cross_region_preserves_original_observation(tmp_path,case):
    repo=create_repository(tmp_path/"race.sqlite")
    state=DirectVerificationRunState()
    calls=[]
    def employer(request):
        calls.append(request.url)
        return detail(123,country="Germany",hours=71 if case=="stale" else 6)
    with httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as client:
        first=persist_admitted_verified_leads([hcl()],repository=repo,brief=US_BRIEF,now=NOW,
            client=client,approved_companies={"greenhouse:acme":"Admitted Fixture"},direct_verification_state=state)
        assert first["rejected_brief"]==1
        if case=="newer_closed":
            job=next(iter(state.observations.values())).result.job
            with repo.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                repo._upsert_jobs_in_connection(connection,[job],NOW.isoformat())
                repo._compact_invalidated_identities_in_connection(connection,[("greenhouse","acme","123")],
                    invalidated_at=NOW+timedelta(seconds=1))
        result=invoke([yub(region="europe")],repo,client,state,brief=_eu_brief(),
            now=NOW+timedelta(hours=2) if case=="stale" else NOW+timedelta(seconds=2),remaining=0)
    assert len(calls)==1 and result["employer_requests_sent"]==0
    if case=="fresh":
        assert result["persisted_jobs"]==1
        with repo.connect() as connection:
            saved=connection.execute("SELECT last_seen_at,payload_json FROM jobs").fetchone()
        assert saved["last_seen_at"]==NOW.isoformat() and "free_index_discovery" in saved["payload_json"]
    elif case=="stale":
        assert result["rejected_freshness"]==1 and result["persisted_jobs"]==0
    else:
        assert result["held_newer_observation"]==1 and result["persisted_jobs"]==0
        with repo.connect() as connection:
            assert connection.execute("SELECT lifecycle FROM jobs").fetchone()["lifecycle"]=="closed"


def test_default_off_and_real_transport_hold_before_work(tmp_path):
    repo=create_repository(tmp_path/"synthetic.sqlite")
    state=DirectVerificationRunState()
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("unexpected GET")),trust_env=False) as mock:
        assert invoke([yub()],repo,mock,state,enabled=False)["authority_held"]==1
    with httpx.Client(trust_env=False) as real:
        assert invoke([yub()],repo,real,state)["authority_held"]==1
    assert not state.attempted


def test_actual_yub_fetch_reservation_before_shared_core_route(tmp_path):
    from test_shared_quota_v2_fixture import EGRESS, _seed_fixture
    from test_shared_quota_v2_fixture import NOW as SLOT

    from job_scout.free_job_indexes import fetch_yubhub
    from job_scout.storage.shared_quota_v2_preview import ProposedSource
    from job_scout.yubhub_fixture_session import (
        TrustedYubHubFixtureEvidence,
        YubHubFixturePage,
        YubHubFixtureSession,
    )
    guard,store,_,_,_=_seed_fixture(tmp_path,records=3,requests=3)
    repo=store.repository
    state=DirectVerificationRunState()
    query={"q":"software engineer","country":"US","arrangement":"remote"}
    source=ProposedSource.YUBHUB
    evidence=TrustedYubHubFixtureEvidence(source,EGRESS[source],1,
        (YubHubFixturePage("us","/search",tuple(query.items())),))
    session=YubHubFixtureSession(guard,evidence)
    index_calls,employer_calls=[],[]
    def index(request):
        index_calls.append(request.url)
        assert guard.diagnostics()["yub_pending"]==3
        return httpx.Response(200,json={"data":{"jobs":[
            {"id":f"synthetic-{n}","title":"Software Engineer","company":"Index hint",
             "location":"Remote, United States","work_arrangement":"remote",
             "source_url":url} for n,url in enumerate((URL,URL.replace("123","124"),URL.replace("acme","unadmitted")))
        ]}})
    def employer(request):
        employer_calls.append(request.url)
        return detail(int(request.url.path.split("/")[-1]))
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        first=persist_admitted_verified_leads([hcl()],repository=repo,brief=US_BRIEF,now=SLOT,
            client=e,approved_companies={"greenhouse:acme":"Admitted Fixture"},direct_verification_state=state)
        assert first["persisted_jobs"]==1
        got=fetch_yubhub(i,store=store,now=SLOT,enabled=True,facets=(),searches=(("us",query),),
            max_records=3,max_requests=1,fixture_session=session)
        assert got.raw_rows==3 and guard.diagnostics()["yub_confirmed"]==3
        result=invoke(got.leads,repo,e,state,now=SLOT,remaining=1)
    assert len(index_calls)==1 and len(employer_calls)==2 and result["employer_requests_sent"]==1
    assert result["persisted_jobs"]==result["duplicate_leads"]==result["deferred_unadmitted"]==1
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]==2


def test_neutral_route_holds_after_mock_response_cookie_mutates_client(tmp_path):
    repo=create_repository(tmp_path/"cookie.sqlite")
    calls=[]
    def employer(request):
        calls.append(request)
        response=detail(int(request.url.path.split("/")[-1]))
        response.headers["Set-Cookie"]="synthetic=never-send"
        return response
    with httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as client:
        result=invoke([yub(),yub(URL.replace("123","124"))],repo,client,DirectVerificationRunState())
    assert len(calls)==1 and "cookie" not in calls[0].headers
    assert result["employer_requests_sent"]==result["persisted_jobs"]==1
    assert result["authority_held"]==1
    assert "never-send" not in repr(result)
