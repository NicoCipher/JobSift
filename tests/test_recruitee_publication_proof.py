"""Sanitized actual-format negative and synthetic positive through shared delivery."""
import json
from datetime import UTC, datetime, timedelta
from html import escape

import httpx
import pytest
from test_ashby_publication_proof import _batch, repo  # noqa: F401
from test_daily_batch import FakeSheets
from test_headcountlabs_verify import NOW as FINAL_NOW
from test_headcountlabs_verify import US_BRIEF, _hcl_record

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import UnknownEligibilityPolicy
from job_scout.export.batch_sheets import sheet_destination
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import _europe_rehearsal_brief, verify_and_route_leads
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import (
    RecruiteePublicationProof,
    delivery_posting_freshness_disposition,
)

BOARD = "skycellag"
SLUG = "full-stack-software-engineer"
URL = f"https://{BOARD}.recruitee.com/o/{SLUG}"
APPLY = URL + "/c/new"
NOW = datetime(2026, 12, 24, 13, tzinfo=UTC)
BRIEF = _europe_rehearsal_brief(US_BRIEF, ["PL"]).model_copy(update={"client_id": "recruitee-proof-fixture"})

# Actual public identity/date/remote fields only. Text and markup are synthetic;
# no raw captured state, tokens, application questions or actual full description.
OFFER = {
    "id": 2141270, "externalId": 2886556, "guid": "h24le", "slug": SLUG,
    "offerDetailsPageId": 397422, "status": "published", "remote": True,
    "hybrid": False, "onSite": False,
}
FORM = (
    '<form id="offer-application-form"><input type="text" name="candidate.name">'
    '<input type="email" name="candidate.email"><label for="cv">CV</label>'
    '<input type="file" id="cv" name="candidate.cv" tabindex="0" '
    'style="width:100%;overflow:hidden;position:absolute;top:0px;left:0px;opacity:0;height:100%;cursor:pointer">'
    '<button type="submit">Submit</button></form>'
)


def html(*, day="2026-12-23", extra="", offer=None, detail_changes=None, company_id=131599):
    offer = OFFER | (offer or {})
    job = {
        "@type": "JobPosting", "identifier": {"@type": "PropertyValue", "value": offer["externalId"], "name": "SkyCell AG"},
        "datePosted": day, "title": "Full-Stack Software Engineer",
        "description": "<p>Develop and maintain production software. This is a fully remote software engineering role in Poland.</p>",
        "jobLocationType": "TELECOMMUTE",
        "applicantLocationRequirements": [{"@type": "Country", "name": name} for name in ("Poland", "Spain", "Romania")],
        "hiringOrganization": {"@type": "Organization", "name": "SkyCell AG"},
        "validThrough": None,
    } | (detail_changes or {})
    props = {
        "appConfig": {
            "site": {"externalId": company_id, "host": BOARD+".recruitee.com", "subdomain": BOARD, "name": "SkyCell AG"},
            "page": {"id": offer["offerDetailsPageId"], "status": "published", "type": "offer_details", "visibility": "public"},
            "offer": offer, "offers": [offer],
        },
    }
    return ('<html><script>window.recruitee.customIntegrationsApi = '
            f'{{companyId:{company_id},offerId:{offer["id"]}}};</script>'
            '<script type="application/ld+json">' + json.dumps(job) +
            '</script><div data-props="' + escape(json.dumps(props), quote=True) + '"></div>' + extra + '</html>')


def lead(*, url=URL, external="2886556", key="synthetic"):
    return extract_headcountlabs_lead(
        _hcl_record(key, url, "recruitee", source_posting_id=external, country="PL",
                    title="Full-Stack Software Engineer"),
        region="eu", allowed_countries={"PL"}, brief=BRIEF,
    )


def route(repository, client, path, *, enabled=True, cap=2, leads=None, now=NOW, key="recruitee-proof", observed_clock=True):
    return verify_and_route_leads(
        leads or [lead()], repository=repository, brief=BRIEF, now=now, client=client,
        max_employer_requests=cap, destination=path, idempotency_key=key,
        employer_publication_recruitee_boards=frozenset({BOARD}) if enabled else frozenset(),
        recruitee_observation_clock=(lambda: now) if observed_clock else None,
    )


@pytest.mark.parametrize(("scenario","count","selected"), [
    ("positive", 2, 1), ("same_day", 2, 1), ("same_day_start_clock_only", 1, 0), ("actual_day_cutoff", 1, 0), ("stale", 1, 0),
    ("future", 1, 0), ("disabled", 0, 0), ("budget", 0, 0),
    ("wrong_id", 1, 0), ("hybrid", 1, 0), ("wrong_region", 1, 0),
    ("changed_form_id", 2, 0), ("closed_form", 2, 0), ("closed_banner", 2, 0), ("hidden_cv", 2, 0),
])
def test_scoped_hcl_route_calendar_proof(repo, tmp_path, scenario, count, selected):  # noqa: F811
    calls = []
    day = {"actual_day_cutoff":"2026-12-21", "stale":"2026-12-01", "future":"2026-12-26", "same_day":"2026-12-24", "same_day_start_clock_only":"2026-12-24"}.get(scenario, "2026-12-23")
    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET" and str(request.url) in (URL, APPLY)
        if str(request.url) == APPLY and scenario == "closed_form":
            return httpx.Response(410)
        changes = {}
        if scenario == "hybrid":
            changes["offer"] = {"hybrid": True}
        if scenario == "wrong_region":
            changes["detail_changes"] = {"applicantLocationRequirements": [{"@type": "Country", "name":"United States"}]}
        if scenario == "changed_form_id" and str(request.url) == APPLY:
            changes["offer"] = {"id": 999999}
        form = FORM if scenario != "hidden_cv" else FORM.replace('<label for="cv">CV</label>', '')
        if scenario == "closed_banner":
            form += '<div>This position is no longer <strong>open</strong>.</div>'
        return httpx.Response(200, text=html(day=day, extra=form if str(request.url)==APPLY else "", **changes),
                              headers={"content-type": "text/html"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = route(repo, client, tmp_path/"review.csv", enabled=scenario!="disabled", observed_clock=scenario!="same_day_start_clock_only",
                       cap=1 if scenario=="budget" else 2,
                       leads=[lead(external="9999")] if scenario=="wrong_id" else None)
    assert report["employer_requests_sent"] == len(calls) == count
    assert report["selected_for_review"] == selected
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == selected
    if selected:
        batch = _batch(repo)
        proof = batch.request.employer_publication_proofs[0]
        assert isinstance(proof, RecruiteePublicationProof)
        assert proof.publication_at is None
        assert proof.earliest_possible == (
            datetime(2026,12,23,10,tzinfo=UTC) if scenario=="same_day"
            else datetime(2026,12,22,10,tzinfo=UTC)
        )
        assert proof.latest_possible == (
            NOW if scenario=="same_day" else datetime(2026,12,24,11,59,59,999999,tzinfo=UTC)
        )
        with repo.connect() as c:
            from job_scout.domain.models import Job
            job = Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()[0])
        assert job.posted_at is None and proof.matches(job)
        missing = DailyBatchRequest.model_validate({**batch.request.model_dump(), "idempotency_key":"legacy-no-proof",
                                                   "employer_publication_proofs":None})
        assert prepare_daily_batch(repository=repo, request=missing).selected_count == 0
        assert delivery_posting_freshness_disposition(
            job=job, proof=proof, require_original_proof=True, max_age_hours=72,
            unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=NOW+timedelta(hours=6),
        ) == "posting_age_unknown"


def _handler(request):
    assert str(request.url) in (URL, APPLY)
    return httpx.Response(200,text=html(extra=FORM if str(request.url)==APPLY else ""),
                          headers={"content-type":"text/html"})


def _confirmed_receipt_and_duplicate_copy_hold(repo, tmp_path):  # noqa: F811
    # Evaluate synthetic day relative to actual disposable execution clock to
    # exercise the real preappend freshness gate instead of freezing it.
    now = FINAL_NOW
    day = (now-timedelta(days=1)).date().isoformat()
    def current_handler(request):
        return httpx.Response(200,text=html(day=day,extra=FORM if str(request.url)==APPLY else ""),
                              headers={"content-type":"text/html"})
    # If wall clock is too early for the previous civil day's lower bound,
    # previous day is still inside 72h; no synthetic midnight age is used.
    path = sheet_destination("example123", "Sheet1")
    with httpx.Client(transport=httpx.MockTransport(current_handler)) as client:
        result = route(repo, client, path, now=now)
    assert result["selected_for_review"] == 1
    batch = _batch(repo)
    sheet = FakeSheets()
    sheet.uncertain = True
    lost = finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet)
    assert lost.status == "failed" and sheet.append_calls == 1 and len(sheet.values) == 2, lost.error
    confirmed = finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet)
    assert confirmed.status == "delivered" and sheet.append_calls == 1 and len(sheet.values) == 2, confirmed.error
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
    calls=[]
    def copy_handler(request):
        calls.append(str(request.url))
        return httpx.Response(200,text=html(day=day,offer={"id":88888,"externalId":77777,"guid":"new-guid","slug":"copy-of-role"}),
                              headers={"content-type":"text/html"})
    copy_url=f"https://{BOARD}.recruitee.com/o/copy-of-role"
    with httpx.Client(transport=httpx.MockTransport(copy_handler)) as client:
        duplicate=route(repo,client,tmp_path/"copy.csv",leads=[lead(url=copy_url,external="77777",key="copy")],now=now,key="copy")
    assert duplicate["selected_for_review"]==0 and calls==[copy_url]
    with httpx.Client(transport=httpx.MockTransport(current_handler)) as client:
        repeat=route(repo,client,tmp_path/"repeat.csv",now=now,key="repeat")
    assert repeat["selected_for_review"]==0


def test_confirmed_receipt_and_duplicate_copy_hold(repo, tmp_path):  # noqa: F811
    _confirmed_receipt_and_duplicate_copy_hold(repo,tmp_path)


from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="requires native disposable PostgreSQL")
def test_native_recruitee_receipt_and_copy_hold(migration_database, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.storage import daily_batches
    from job_scout.storage.postgres import PostgresRepository
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return FINAL_NOW.astimezone(tz) if tz else FINAL_NOW.replace(tzinfo=None)
    monkeypatch.setattr(daily_batches,"datetime",Frozen)
    _confirmed_receipt_and_duplicate_copy_hold(PostgresRepository(migration_database,initialized_only=True),tmp_path)


def test_normal_runner_keeps_bound_calendar_proof_without_fake_posted_at(repo, tmp_path):  # noqa: F811
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.recruitee_publication import (
        stage_recruitee_publication,
        verify_recruitee_publication,
    )
    from job_scout.sourcing_plan import load_recent_inventory_snapshot
    from job_scout.storage.daily_batches import DailyBatchStore
    DailyBatchStore(repo)
    day=(FINAL_NOW-timedelta(days=1)).date().isoformat()
    def handler(request):
        return httpx.Response(200,text=html(day=day,extra=FORM if str(request.url)==APPLY else ""),
                              headers={"content-type":"text/html"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status,count,job,proof=verify_recruitee_publication(
            lead(),BRIEF,now=FINAL_NOW,client=client,repository=repo,
            authorized_boards=frozenset({BOARD}),remaining_requests=2,observation_clock=lambda: FINAL_NOW,
        )
    assert status=="employer_calendar_publication_verified" and count==2 and job.posted_at is None
    assert stage_recruitee_publication(repo,job,BRIEF,proof,now=FINAL_NOW)
    config=LiveRunnerConfig(
        plan_path=tmp_path/"unused.json",database_path=tmp_path/"unused.sqlite",
        csv_path=tmp_path/"unused.csv",reports_dir=tmp_path/"reports",
        spreadsheet_id=None,sheet_tab=None,quota=5,interval_seconds=3600,timezone="UTC",
        auto_release=False,allow_partial=False,run_once=True,source_before_delivery=False,validation_only=True,
    )
    outcome=run_once(
        config,repository=repo,brief_override=BRIEF,plan_id_override="fixture-plan",
        brief_revision_id_override="revision",brief_sha256_override="a"*64,
        recent_inventory_snapshot=load_recent_inventory_snapshot(repository=repo,evaluated_at=FINAL_NOW),
        employer_publication_proofs=(proof,),
    )
    assert outcome["action"]=="validated" and outcome["selected_count"]==1
    assert _batch(repo).request.employer_publication_proofs==(proof,)
    assert not config.csv_path.exists()


@pytest.mark.parametrize("scenario", ["changed_date", "known_edit", "closed", "same_id_changed_guid", "negative_index"])
def test_known_recruitee_contradictions_hold_before_application(repo, tmp_path, scenario):  # noqa: F811
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        assert route(repo,client,tmp_path/"first.csv")["selected_for_review"]==1
    if scenario=="closed":
        with repo.connect() as c:
            c.execute("UPDATE jobs SET lifecycle='closed'")
    calls=[]
    def handler(request):
        calls.append(str(request.url))
        assert str(request.url)==URL
        return httpx.Response(
            200,text=html(day="2026-12-24" if scenario=="changed_date" else "2026-12-23",
                          offer={"guid":"changed"} if scenario=="same_id_changed_guid" else None,
                          detail_changes={"description":"<p>Develop new backend software in Poland.</p>"} if scenario=="known_edit" else None),
            headers={"content-type":"text/html"})
    leads=[lead()]
    if scenario=="negative_index":
        negative=_hcl_record("negative",URL,"recruitee",source_posting_id="2886556",country="PL",
                             title="Full-Stack Software Engineer")
        negative["stale"]=True
        leads.append(extract_headcountlabs_lead(negative,region="eu",allowed_countries={"PL"},brief=BRIEF))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=route(repo,client,tmp_path/"second.csv",key="second",leads=leads)
    assert result["selected_for_review"]==0
    assert calls==([] if scenario=="negative_index" else [URL])


def test_exact_calendar_lower_cutoff_then_one_second_holds(repo,tmp_path):  # noqa: F811
    now=datetime(2026,12,24,10,tzinfo=UTC)
    def handler(request):
        return httpx.Response(200,text=html(day="2026-12-22",extra=FORM if str(request.url)==APPLY else ""),
                              headers={"content-type":"text/html"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert route(repo,client,tmp_path/"cutoff.csv",now=now)["selected_for_review"]==1
    proof=_batch(repo).request.employer_publication_proofs[0]
    from job_scout.domain.models import Job
    with repo.connect() as c:
        job=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()[0])
    assert proof.earliest_possible==now-timedelta(hours=72)
    assert delivery_posting_freshness_disposition(
        job=job,proof=proof,require_original_proof=True,max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT,evaluated_at=now+timedelta(seconds=1),
    )=="posting_age_unknown"


def test_review_snapshot_does_not_invent_calendar_timestamp_or_age(repo,tmp_path):  # noqa: F811
    from test_client_sheet_destinations import FakeClientSheet

    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
    from job_scout.review_snapshot import review_snapshot
    now=datetime.now(UTC)
    day=(now-timedelta(days=1)).date().isoformat()
    def handler(request):
        return httpx.Response(200,text=html(day=day,extra=FORM if str(request.url)==APPLY else ""),
                              headers={"content-type":"text/html"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert route(repo,client,tmp_path/"snapshot.csv",now=now)["selected_for_review"]==1
    batch=_batch(repo)
    fake=FakeClientSheet()
    target=ClientSheetDestinationStore(repo).register_google_sheet(
        client_id=BRIEF.client_id,destination_id="test-preview",display_name="Synthetic",
        spreadsheet="sheet123",tab_name="Jobs",column_mapping={"Job Title":"Role","Company Name":"Company","Job Link":"URL"},
        gateway=fake,
    )
    ClientDeliveryProfileStore(repo).upsert(
        client_id=BRIEF.client_id,destination_id=target.destination_id,sourcing_plan_id="synthetic",
        daily_quota=5,status="active",delivery_mode="review",timezone="UTC",
    )
    registered=prepare_daily_batch(repository=repo,request=DailyBatchRequest.model_validate({
        **batch.request.model_dump(),"destination":target.logical_uri,"destination_id":target.destination_id,
        "destination_config_sha256":target.config_sha256,"idempotency_key":"snapshot",
    }))
    data=review_snapshot(repo,profile_id=delivery_profile_control_id(BRIEF.client_id,target.destination_id),
                        batch_id=registered.batch_id)
    assert data["safe_to_release"] is True
    item=data["items"][0]
    assert item["posted_at"] is None and item["age_hours"] is None
    assert any("exact posting time and age are unknown" in warning for warning in item["warnings"])
    assert len(fake.values)==1


def test_post_form_clock_advances_batch_evaluation_without_earlier_fake_bound(repo,tmp_path):  # noqa: F811
    calls=[]
    completed=NOW+timedelta(seconds=5)
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200,text=html(day=NOW.date().isoformat(),extra=FORM if str(request.url)==APPLY else ""),
                              headers={"content-type":"text/html"})
    def clock():
        assert calls==[URL,APPLY]
        return completed
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=verify_and_route_leads(
            [lead()],repository=repo,brief=BRIEF,now=NOW,client=client,
            max_employer_requests=2,destination=tmp_path/"clock.csv",
            employer_publication_recruitee_boards=frozenset({BOARD}),recruitee_observation_clock=clock,
        )
    assert result["selected_for_review"]==1
    request=_batch(repo).request
    proof=request.employer_publication_proofs[0]
    assert proof.post_response_observation is True
    assert proof.verified_at==proof.latest_possible==request.freshness_evaluated_at==completed
    assert proof.publication_at is None
