"""One disposable Pegel integration proof; not an operational transport or issuer."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.free_job_indexes import fetch_pegel, verify_free_index_leads
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.search_brief import SearchBrief
from job_scout.shared_index_session import scheduled_scope_id
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    QuotaDenial,
    RunScope,
    SharedIndexQuota,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore

NOW = datetime(2026, 12, 25, 8, 43, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fixture_delivery_clock(monkeypatch):
    """Use the fixture's evaluation time at the actual delivery freshness gate."""
    from job_scout.storage import daily_batches

    class FixtureDeliveryTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", FixtureDeliveryTime)


def test_pegel_fixture_with_existing_shared_quota_admission_and_receipt(tmp_path):
    """Preserve source identity and shared allowance using real local stores only."""
    repository = create_repository(tmp_path / "fixture.sqlite")
    store = SourceDiscoveryStore(repository)
    quota = SharedIndexQuota(store, clock=lambda: NOW)
    scope = RunScope(scheduled_scope_id(NOW), record_cap=2, request_cap=2)
    floor = ProviderFloor(NOW.date().isoformat(), NOW.strftime("%Y-%m"), records=0, requests=0)
    bootstrap = quota.reserve(scope, ordinal=0, source="headcountlabs", max_records=0,
                              floor=floor, bootstrap=True, require_bootstrapped=True)
    assert bootstrap is not None
    assert quota.settle(bootstrap, actual_records=0, floor=floor)
    # Distinct source labels are mandatory; there is no approved YubHub quota lane.
    with pytest.raises(ValueError, match="source"):
        quota.reserve(scope, ordinal=1, source="yubhub", max_records=1, floor=floor,
                      require_bootstrapped=True)

    allowed_url = "https://job-boards.greenhouse.io/fixtureapproved/jobs/101"
    held_url = "https://job-boards.greenhouse.io/fixtureunadmitted/jobs/202"
    candidate = candidate_from_url(allowed_url)
    assert candidate is not None
    store.observe_candidate(**candidate, discovery_source="fixture-reviewed", crawl_id="synthetic",
                            query_id="fixture", captured_at="20261225084300",
                            discovered_url=allowed_url, observed_at=NOW)
    store.record_health(target_identity=candidate["target_identity"], checked_at=NOW,
                        result={"classification":"active","request_count":1,"http_status":200,
                                "current_postings":1,"inventory_exact":True,"error":None})
    approved = {target.target_identity: target.company_hint for target in store.admitted_targets(now=NOW)}
    assert len(approved) == 1

    # Supplied partial fictional contract (not captured provider data).
    rows = [
        {"id":"pegel-fixture-a","title":"Software Engineer","company":{"name":"Fixture"},
         "remoteModeTier":"remote-only","status":"active","postedAt":NOW.isoformat(),
         "atsUrl":allowed_url,"pegelUrl":"https://pegel.berlin/jobs/fixture-a"},
        {"id":"pegel-fixture-b","title":"Software Engineer","company":{"name":"Unadmitted"},
         "remoteModeTier":"remote-only","status":"active","postedAt":NOW.isoformat(),
         "atsUrl":held_url,"pegelUrl":"https://pegel.berlin/jobs/fixture-b"},
    ]
    index_calls = []
    def fake_authorized_index(request):
        # This is a test-only trusted harness. Charge before generating a fake
        # public source response; it is not a production authority constructor.
        assert request.method == "GET"
        assert request.url.host == "pegel.berlin" and request.url.path == "/api/v1/jobs"
        assert request.url.params["pageSize"] == "2"
        permit = quota.reserve(scope, ordinal=1, source="pegel", max_records=2,
                               floor=floor, require_bootstrapped=True)
        assert permit is not None
        index_calls.append(request.method)
        assert quota.settle(permit, actual_records=len(rows), floor=floor)
        return httpx.Response(200, json={"data":rows,"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":2,"totalCount":2,"totalPages":1}})

    with httpx.Client(transport=httpx.MockTransport(fake_authorized_index), trust_env=False) as client:
        fetched = fetch_pegel(client, store=store, now=NOW, enabled=True, markets=("berlin",),
                             max_requests=1,max_records=2)
    assert fetched.raw_rows == 2 and fetched.requests_made == len(index_calls) == 1
    assert quota.reserve(scope, ordinal=2, source="pegel", max_records=1, floor=floor,
                         require_bootstrapped=True) is None
    assert quota.last_denial is QuotaDenial.RUN_REQUEST_CAP
    diagnostics = quota.diagnostics()
    assert diagnostics["hcl_requests"] == 1 and diagnostics["pegel_requests"] == 1
    assert diagnostics["pegel_confirmed"] == 2 and diagnostics["hcl_confirmed"] == 0
    assert not diagnostics["admission_authority"]  # quota does not certify eligibility

    # Explicit fixture-only intersection with the actual admission snapshot.
    # The adapter itself must never assume this authority in live operation.
    eligible = [item for item in fetched.leads if item.ats_candidate
                and item.ats_candidate["target_identity"] in approved]
    assert [item.record_id for item in eligible] == ["pegel-fixture-a"]
    brief = SearchBrief.model_validate({
        "brief_version":"operator-style-sourcing-brief-v1",
        "client_id":"europe_software_remote_v1",
        "target_roles":["Software Engineer"],"preferred_terms":["software"],
        "target_market":{"countries":["Germany"],"intent":"must","unknown_policy":"reject"},
        "work_mode":{"modes":["remote"],"intent":"must","unknown_policy":"reject"},
        "posting_freshness":{"max_age_hours":72,"unknown_policy":"reject"},
        "delivery_policy":{"max_jobs_per_employer_per_batch":2},
    })
    employer_calls = []
    def fake_employer(request):
        assert request.url.path == "/v1/boards/fixtureapproved/jobs/101"
        employer_calls.append(request.method)
        return httpx.Response(200,json={"id":101,"title":"Software Engineer",
            "location":{"name":"Remote, Germany"},"absolute_url":allowed_url,
            "content":"<p>Build backend software and APIs.</p>",
            "first_published":(NOW-timedelta(hours=6)).isoformat()})
    with httpx.Client(transport=httpx.MockTransport(fake_employer),trust_env=False) as client:
        results=verify_free_index_leads(eligible,client=client,now=NOW,europe_brief=brief,
                                       max_employer_requests=1)
    assert len(employer_calls)==1
    assert len(results)==1 and results[0].verification_status=="fixture_strong_match"
    assert results[0].origin_source=="pegel" and results[0].region=="europe"
    job=results[0].job
    assert job is not None and job.source=="greenhouse"
    assert job.posted_at==NOW-timedelta(hours=6)
    assert job.raw_metadata["free_index_discovery"]["index_source"]=="pegel"
    assert "headcountlabs_discovery" not in job.raw_metadata
    assert job.raw_metadata["free_index_discovery"]["authoritative_publication_date"] is False

    # Explicitly disposable downstream handoff, not proof of accepting form or
    # authorization to publish a real link. Reuse existing regional batch paths.
    repository.upsert_jobs([job])
    _, ids=evaluate_recent_inventory(repository=repository,brief=brief,
                                    retention_hours=72,evaluated_at=NOW)
    assert len(ids)==1
    destination=str(tmp_path/"fictional-europe.csv")
    batch_store=DailyBatchStore(repository)
    def prepare(key):
        return prepare_daily_batch(repository=repository, request=DailyBatchRequest(
            client_id=brief.client_id, destination=destination, idempotency_key=key,
            requested_quota=2, include_needs_review=False, max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72, unknown_posting_age_policy="reject",
            freshness_evaluated_at=NOW, evidence_scope_id=key, evaluation_id=key,
            candidate_job_ids=ids, evidence_sha256=batch_store.evidence_digest(brief.client_id,ids)))
    batch=prepare("fixture-eu-batch")
    assert len(batch.items)==1
    finalize_daily_batch(repository=repository,batch_id=batch.batch_id)
    delivered=(tmp_path/"fictional-europe.csv").read_bytes()
    assert delivered
    finalize_daily_batch(repository=repository,batch_id=batch.batch_id)
    assert (tmp_path/"fictional-europe.csv").read_bytes()==delivered
    assert not prepare("fixture-eu-replay").items
