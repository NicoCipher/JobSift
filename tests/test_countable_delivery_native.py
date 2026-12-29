"""Native disposable one-session compact publication; no live transport or Sheet."""
import hashlib
import os
import socket
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_postgres_integration import migration_database  # noqa: F401
from test_private_delivery_receiver import BOARD, CANONICAL, FORM, POST, Gateway

from job_scout.application_proof import probe_application
from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    DELIVERY_FIELDS_V2,
    ClientSheetDestinationStore,
)
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import Job, SearchBrief
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.managed_receipt_release import (
    ManagedReleaseApproval,
    ManagedReleaseHeld,
    release_managed_receipt,
)
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.private_delivery_evidence import utc_text
from job_scout.private_delivery_receiver import (
    PrivateDeliveryFixtureScope,
    _stage_compact_fixture,
    fixture_scope_sha256,
)
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore

# Gate before pytest resolves the destructive migration_database fixture. Only
# the known disposable CI loopback service (or explicit identical local test)
# is admitted; never use an arbitrary DB URL, even if it is on loopback.
_LOCAL_ADMIN = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
_LOCAL_DB = "postgresql://postgres:postgres@127.0.0.1:5432/jobsift_migration_ci"
_FORBIDDEN_ENV = {
    "NEON_DATABASE_URL", "DATABASE_URL", "TURSO_DATABASE_URL",
    "TURSO_AUTH_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON",
}
pytestmark = pytest.mark.skipif(
    os.getenv("JOBSIFT_TEST_POSTGRES_URL") != _LOCAL_ADMIN
    or not (os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("JOBSIFT_COUNTABLE_LOCAL_TEST") == "1")
    or any(name.startswith("PG") or name in _FORBIDDEN_ENV for name in os.environ),
    reason="requires explicitly authorized sterile disposable loopback PostgreSQL CI service",
)


@pytest.mark.parametrize("case", [
    "manual", "primary", "ashby", "date_scope", "baseline", "success", "lost", "delayed", "revoked", "wrong_tab", "duplicate", "changed",
])
def test_native_counted_compact_stage_and_release(migration_database, monkeypatch, case):  # noqa: F811
    """Exercise the existing native stage and writer, not a hosted receiver."""
    import psycopg
    from psycopg.rows import dict_row

    assert migration_database == _LOCAL_DB
    assert not any(name.startswith("PG") or name in _FORBIDDEN_ENV for name in os.environ)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")

    def deny_python_transport(*_args, **_kwargs):
        raise AssertionError("Python network forbidden in native test")

    # Native libpq uses the exact numeric loopback DSN; deny all Python
    # socket traffic so incidental HTTP/Google connections cannot escape.
    monkeypatch.setattr(socket.socket, "connect", deny_python_transport)
    monkeypatch.setattr(socket, "getaddrinfo", deny_python_transport)
    now = datetime.now(UTC)
    posted = now - timedelta(hours=8)
    brief = SearchBrief.model_validate({
        "client_id": "native-counted-fixture", "target_roles": ["Software Engineer"],
        "target_market": {"countries": ["United States"], "intent": "must", "unknown_policy": "review"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "review"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
        "preferred_terms": [],
    })
    calls = []

    if case == "ashby":
        from test_ashby_board_review import _row
        from test_headcountlabs_verify import US_BRIEF

        brief = US_BRIEF.model_copy(update={"client_id": brief.client_id})
        ashby_row = _row(1, publishedAt=posted.isoformat())

    def employer(request):
        calls.append(request.url.host)
        if case == "ashby":
            if request.url.host == "api.ashbyhq.com":
                return httpx.Response(200, json={"jobs":[ashby_row]})
            assert str(request.url) == ashby_row["applyUrl"]
            return httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"})
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": POST, "name": "Senior Software Engineer", "active": True,
                "releasedDate": posted.isoformat(), "postingUrl": CANONICAL,
                "applyUrl": CANONICAL + "/apply", "company": {"identifier": BOARD, "name": "Fictional"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Develop software remotely. " + "Build software. " * 40}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"})

    physical = []

    def controlled(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(_LOCAL_DB, **kwargs)

    gateway = Gateway()
    mapping = {"Job Title": "Role", "Company Name": "Company", "Job Link": "URL"}
    if case in {"manual", "primary", "ashby", "date_scope"}:
        fields = DELIVERY_FIELDS_V2 if case == "date_scope" else DELIVERY_FIELDS
        mapping = {name: name for name in fields}
        gateway.rows = [list(fields)]
    def admitted_session():
        return SequentialCountedRepositorySession(
            controlled_connector=controlled, database_url=_LOCAL_DB, row_factory=dict_row,
            clock=time.monotonic, deadline=time.monotonic() + 60, max_leases=64,
        )

    session = admitted_session()
    with session, httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as ats:
        repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
        destination = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=brief.client_id, destination_id="fixture-dest", display_name="Fixture",
            spreadsheet="fixture-sheet", tab_name="Jobs",
            column_mapping=mapping,
            gateway=gateway,
        )
        profiles = ClientDeliveryProfileStore(repo)
        profile = profiles.upsert(
            client_id=brief.client_id, destination_id=destination.destination_id,
            sourcing_plan_id="fixture-plan", daily_quota=1, timezone="UTC",
            status="paused", delivery_mode="review",
        )
        managed = OperatorClientStore(repo).upsert(
            client_id=brief.client_id, display_name="Fixture", destination_id=destination.destination_id,
            destination_name="Fixture", sourcing_plan_id="fixture-plan", brief=brief,
        )
        profile = profiles.update_controls(profile, status="active")
        expiry = now + timedelta(minutes=10)
        scope = PrivateDeliveryFixtureScope(
            1, 1, "a" * 40, hashlib.sha256(b"synthetic stage test").hexdigest(), str(uuid4()),
            utc_text(expiry), 2, brief.client_id, delivery_profile_control_id(brief.client_id, destination.destination_id),
            destination.destination_id, destination.config_sha256, destination.spreadsheet_id, destination.sheet_id,
            _stable_brief_fingerprint(brief), "smartrecruiters", BOARD, "Fictional",
            allow_compact_prepare=True, managed_revision=managed.brief_revision,
            managed_brief_sha256=managed.brief_sha256,
        )
        if case in {"manual", "primary", "ashby"}:
            batch, expiry, preparation = _exercise_recurring_handoff(repo, scope, brief, profile, employer, monkeypatch, now, case)
            assert len(calls) == 2 and not gateway.appends
        else:
            grant = {"grant_id":scope.grant_id,"policy_sha256":fixture_scope_sha256(scope),
                     "expires_at":expiry,"max_requests":2,"now":now}
            assert SourceDiscoveryStore(repo).claim_publication_grant(**grant)
            assert not SourceDiscoveryStore(repo).claim_publication_grant(**grant)

            # Mock employer verification is unchanged. This tests only the
            # compact stage's native transaction sequence, not hosted authority.
            observed = observe_exact_core_posting(
                ExactPostingRequest({"source": "smartrecruiters", "coordinates": {"board": BOARD}}, "Fictional", POST, None),
                origin=DiscoveryOrigin("headcountlabs", "fixture-record", {}), client=ats, now=now,
            )
            detail_at = datetime.now(UTC)
            assert observed.job is not None and observed.status == "verified"
            assert observed.freshness_status == "fresh_72h"
            match = match_job(observed.job, brief)
            assert match.decision.value == "possible_match"
            form = probe_application(observed.job, ats, remaining_requests=1, retain_observed_form_url=True)
            form_at = datetime.now(UTC)
            assert form.status == "visible_application_controls" and len(calls) == 2
            batch = _stage_compact_fixture(
                repository=repo, job=observed.job, match=match, brief=brief, scope=scope,
                expiry=expiry, form=form, now=now, detail_observed_at=detail_at,
                form_observed_at=form_at, source_record_id="fixture-record",
            )
            assert batch.selected_count == 1
            with repo.connect() as connection:
                row = connection.execute("SELECT payload_json FROM jobs WHERE id=?", (observed.job.id,)).fetchone()
            stored = Job.model_validate_json(row["payload_json"])
            assert stored.description_text is None and stored.description_html is None
            if case != "baseline":
                _exercise_approved_release(case, repo, batch, scope, expiry, gateway, monkeypatch)
                assert len(physical) == 1 and session._leases <= 64
                return
            checked, _, remaining = profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
            assert checked.generation_id == batch.generation_id and remaining == 1
            # A write that succeeds but loses its reply must retain the first
            # durable journal transaction. The same generation reconciles only.
            gateway.lose_ack = True
            uncertain = finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
                sheets_gateway=gateway,
            )
            assert uncertain.status != "delivered" and gateway.appends == 1
            delivered = finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
                sheets_gateway=gateway,
            )
            assert delivered.status == "delivered" and gateway.appends == 1
            replay = finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
                sheets_gateway=gateway,
            )
            assert replay.status == "delivered" and gateway.appends == 1
            paused = profiles.update_controls(profile, status="paused")
            assert paused.status == "paused"
            assert len(physical) == 1 and 4 < session._leases <= 64
    assert len(physical) == 1 and session._raw.closed
    if case in {"manual", "primary", "ashby"}:
        # Release is a separate approval and counted operation. Do not
        # consume a second connection from the verification reservation.
        with admitted_session() as release_session:
            repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
            link = ashby_row["applyUrl"] if case == "ashby" else CANONICAL + "/apply"
            _exercise_approved_release("lost", repo, batch, scope, expiry, gateway, monkeypatch, preparation,
                                       link, ashby_row["descriptionPlain"] if case == "ashby" else "")
            assert 1 < release_session._leases <= 64
        assert len(physical) == 2


def _exercise_approved_release(case, repo, batch, scope, expiry, gateway, monkeypatch, preparation=None,
                               expected_link=None, expected_description=""):
    """Actual counted guard and writer with a fake Google HTTP session only."""
    import google.auth
    import google.auth.transport.requests

    approval = ManagedReleaseApproval(
        scope.client_id, scope.profile_id, scope.destination_id, scope.destination_sha256,
        scope.spreadsheet_id, scope.sheet_id, batch.batch_id, batch.generation_id,
        batch.request.evaluation_id, expiry, "append_one",
    )
    calls = []
    writes = []
    after_reads = []
    root = f"https://sheets.googleapis.com/v4/spreadsheets/{scope.spreadsheet_id}"

    class Response:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

        def raise_for_status(self):
            pass

    class Session:
        def get(self, url, **kwargs):
            assert url == root
            assert kwargs["allow_redirects"] is False
            if "ranges" not in kwargs["params"]:
                calls.append("metadata")
                return Response({"sheets": [{"properties": {"sheetId": 17, "title": "Jobs"}}]})
            assert kwargs["params"]["ranges"] == "'Jobs'"
            assert "rowData(values(formattedValue))" in kwargs["params"]["fields"]
            calls.append("read")
            rows = gateway.read_rows("fixture-sheet", "Jobs")
            if case == "duplicate" and calls.count("read") >= 2:
                rows.append(["Other", "Fictional", CANONICAL])
            if writes:
                after_reads.append(True)
                if case == "changed" and len(after_reads) == 2:
                    rows[-1][0] = "Externally changed"
            return Response({"spreadsheetId": scope.spreadsheet_id, "sheets": [{
                "properties": {"sheetId": 18 if case == "wrong_tab" else 17, "title": "Jobs"},
                "data": [{"rowData": [
                    {"values": [{"formattedValue": value} if value else {} for value in row]}
                    for row in rows
                ]}],
            }]})

        def post(self, url, *, json, allow_redirects, **kwargs):
            assert allow_redirects is False
            assert url == root + ":batchUpdate" and not writes
            request, = json["requests"]
            append = request["appendCells"]
            assert append["sheetId"] == 17 and append["fields"] == "userEnteredValue"
            row, = append["rows"]
            values = [cell["userEnteredValue"]["stringValue"] for cell in row["values"]]
            writes.append(values)
            if case != "delayed":
                gateway.rows.append(values)
            if case in {"lost", "delayed"}:
                raise OSError("synthetic transport interruption")
            return Response({})

    monkeypatch.setattr(google.auth, "default", lambda **kwargs: (object(), None))
    monkeypatch.setattr(google.auth.transport.requests, "AuthorizedSession",
                        lambda credentials, max_refresh_attempts: Session() if max_refresh_attempts == 0 else None)

    def invoke(pin=approval, authorize=lambda _: True):
        if preparation is not None:
            return preparation.release(repository=repo, approval=pin, authorize=authorize)
        return release_managed_receipt(repository=repo, approval=pin, authorize=authorize,
                                       clock=lambda: datetime.now(UTC))

    if case == "date_scope":
        with pytest.raises(ManagedReleaseHeld):
            invoke()
        assert not calls and not writes
        result = invoke(replace(approval, action="append_one_with_date"))
        assert result == {"confirmed_rows": 1, "append_attempts": 1, "replay_appends": 0}
        assert len(writes) == 1 and writes[0][-1].startswith("Pending:")
        return
    if preparation is not None:
        with pytest.raises(ManagedReleaseHeld):
            invoke(replace(approval, generation_id="not-this-generation"))
        assert not calls
    if case == "success":
        for changed in (
            {"generation_id": "wrong"}, {"sheet_id": 19}, {"spreadsheet_id": "wrong"},
            {"evaluation_id": "wrong"}, {"expires_at": datetime.now(UTC)},
            {"action": "reconcile_only"}, {"profile_id": "wrong"}, {"destination_sha256": "f" * 64},
        ):
            with pytest.raises(ManagedReleaseHeld):
                invoke(replace(approval, **changed))
        with pytest.raises(ManagedReleaseHeld):
            invoke(authorize=lambda _: False)
        assert not calls
    if case in {"revoked", "wrong_tab", "duplicate"}:
        with pytest.raises(ManagedReleaseHeld):
            invoke(authorize=lambda pin: pin == approval and (case != "revoked" or calls.count("read") < 4))
        assert not writes
        return
    if case == "changed":
        with pytest.raises(ManagedReleaseHeld):
            invoke()
        assert len(writes) == 1 and len(after_reads) == 2
        return
    if case == "delayed":
        for _ in range(2):
            with pytest.raises(ManagedReleaseHeld):
                invoke()
            assert len(writes) == 1 and len(gateway.rows) == 1
        gateway.rows.append(writes[0])
        result = invoke(replace(approval, action="reconcile_only"))
    else:
        result = invoke()
    assert result == {"confirmed_rows": 1, "append_attempts": int(case != "delayed"), "replay_appends": 0}
    assert len(writes) == 1 and len(after_reads) >= 2
    if expected_link is None:
        expected_link = CANONICAL + "/apply"
    assert writes[0][:3] == ["Senior Software Engineer", "Fictional", expected_link]
    if preparation is not None:
        assert len(writes[0]) == len(DELIVERY_FIELDS)
        assert writes[0][3] == expected_description and writes[0][6] == batch.batch_id
        assert writes[0][8] == batch.items[0].representative_job_id
    assert invoke() == {"confirmed_rows": 1, "append_attempts": 0, "replay_appends": 0}
    assert len(writes) == 1

def _exercise_recurring_handoff(repo, scope, brief, profile, employer, monkeypatch, now, mode):
    from test_headcountlabs_verify import _hcl_record

    from job_scout import managed_recurring_verification as runner
    from job_scout.headcount_precharged_verification import (
        CorePageGrant,
        recurring_profile_control_sha256,
    )
    from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
    from job_scout.headcount_recurring_source import (
        RecurringDiscoveryPage,
        VerifiedStandingHeadcountScope,
    )
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.index_recurring_run_scope import VerifiedRecurringRun
    from job_scout.operator_clients import provisioning_payload_sha256
    from job_scout.storage.daily_batches import DailyBatchStore
    from job_scout.storage.shared_index_journal import IndexJournalHeld

    hour = now.replace(minute=0, second=0, microsecond=0)
    expiry = min(hour + timedelta(hours=1), now + timedelta(minutes=10))
    if expiry - now < timedelta(seconds=5):
        pytest.skip("hourly boundary")
    ashby = mode == "ashby"
    registry = {"ashby:acme": "Fictional"} if ashby else {f"smartrecruiters:{BOARD}": "Fictional"}
    sha = provisioning_payload_sha256(registry)
    snapshot = RecurringRegistrySnapshot(tuple(registry.items()), "b"*64, None, sha, "mixed" if ashby else "core", False, now)
    run = VerifiedRecurringRun(1, "a"*40, hour, "primary" if ashby else mode, now)
    grant = CorePageGrant(brief.client_id, scope.profile_id, scope.destination_id, scope.destination_sha256,
                          sha, expiry, 5, scope.grant_id, "f"*64)
    options = {}
    if ashby:
        import json
        from pathlib import Path

        from test_workable_private_review import KEY

        from job_scout.publication_grant_policy import load_publication_grant_bytes

        raw = json.dumps({
            "version": "publication-preparation-v1", "grant_id": scope.grant_id,
            "expires_at": expiry.isoformat(), "client_id": brief.client_id,
            "profile_id": scope.profile_id, "destination_id": scope.destination_id,
            "destination_sha256": scope.destination_sha256, "brief_sha256": scope.managed_brief_sha256,
            "provider_boards": [["ashby", ["acme"]]], "max_requests": 5, "board_discovery_enabled": True,
        }).encode()
        grant = load_publication_grant_bytes(raw, hashlib.sha256(raw).hexdigest(), database=Path("unused"),
            output=Path("unused"), client_id=brief.client_id, profile_id=scope.profile_id, now=now)
        options = {"review_key": KEY, "authorize_ashby_board": lambda *args: args == (run, grant, snapshot)}
    calls = []
    def policy(_, **kwargs):
        witness = kwargs["profile_witness"]
        assert witness.profile_control_sha256 == recurring_profile_control_sha256(profile, grant.destination_sha256)
        assert witness.stored_brief_sha256 == scope.managed_brief_sha256
        assert witness.stable_brief_sha256 == scope.brief_sha256
        assert witness.approved_registry_sha256 == sha and witness.downstream_verification_admitted
        return VerifiedStandingHeadcountScope(
            run, "a"*64, expiry, witness.stored_brief_sha256, witness.stable_brief_sha256,
            witness.profile_control_sha256, witness.managed_revision, "us", 50, True, True, True,
            True, True, sha, snapshot, now,
        )

    def source(bound, **kwargs):
        calls.append("list")
        assert kwargs["brief"] == brief and bound.run is run and bound.registry_snapshot is snapshot
        if ashby:
            return RecurringDiscoveryPage(hour, (), (("ashby",0),), (), _scope=bound)
        raw = _hcl_record("fictional", CANONICAL, "smartrecruiters", country="US", source_posting_id=POST)
        raw["postings"][0]["application_url"]["value"] = CANONICAL + "/apply"
        lead = extract_headcountlabs_lead(raw, region="us", allowed_countries={"US"}, brief=brief)
        return RecurringDiscoveryPage(hour, (lead,), (), (), _scope=bound)

    monkeypatch.setattr(runner, "verify_recurring_run", lambda *a, **kw: run)
    monkeypatch.setattr(runner, "parse_standing_headcount_policy", policy)
    monkeypatch.setattr(runner, "produce_recurring_page", source)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: employer(request))

    def invoke(approved):
        return runner.run_admitted_verification(
            repository=repo, env={}, raw_policy=b"fixture", policy_sha256="a"*64,
            account_witness=None, registry=snapshot, grant=grant,
            authorize=lambda *args: approved and args == (run, grant, snapshot),
            installation_token="fixture", account_key="fixture", checkpoint_key=b"k"*32, **options,
        )

    with pytest.raises(IndexJournalHeld):
        invoke(False)
    assert calls == []
    result = invoke(True)
    assert (result.observed, result.employer_requests, result.prepared) == (int(not ashby), 2, 1)
    assert result.batch_id not in repr(result)
    batch = DailyBatchStore(repo).get(result.batch_id)
    assert batch.generation_id == result.generation_id
    assert batch.request.evaluation_id == result.evaluation_id
    if ashby:
        assert len(batch.request.ashby_publication_proofs) == 1
    else:
        assert result.evaluation_id == scope.grant_id
    with pytest.raises(IndexJournalHeld):
        invoke(True)
    assert calls == ["list"]
    return batch, expiry, result


@pytest.mark.parametrize("scheduled", [False, True])
def test_direct_native_source_and_release_one_counted_session(
    migration_database, monkeypatch, tmp_path, scheduled,  # noqa: F811
):
    """One existing direct employer-board observation and counted original writer."""
    import json

    import psycopg
    from psycopg.rows import dict_row
    from test_ashby_board_review import _row
    from test_headcountlabs_verify import US_BRIEF

    from job_scout import headcount_hourly_session, managed_receipt_release, manual_yield
    from job_scout import neon_provider_backed_pilot as pilot
    from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
    from job_scout.production_registry import ProductionSourceRegistry
    from job_scout.strict_generation_scope import Binding

    assert migration_database == _LOCAL_DB
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network forbidden"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("DNS forbidden"))
    now = datetime.now(UTC)
    # The real writer checks wall time. Avoid starting inside the final
    # seconds of a slot where the scheduled permission must expire.
    if scheduled and now.minute == 59 and now.second >= 55:
        time.sleep(60 - now.second)
        now = datetime.now(UTC)
    deadline = now + timedelta(minutes=5)
    monkeypatch.setattr(pilot, "_PILOT_END", now + timedelta(hours=1))
    brief = SearchBrief.model_validate(US_BRIEF.model_dump(mode="json") | {
        "client_id": "nicocipher",
        "work_mode": US_BRIEF.work_mode.model_dump(mode="json") | {"reject_recurring_in_person_attendance": True},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
    })
    files = tmp_path / "config"
    (files / "source_registries").mkdir(parents=True)
    (files / "sourcing_plans").mkdir()
    raw = brief.model_dump_json().encode()
    (files / "search_briefs").mkdir()
    brief_path = files / "search_briefs" / "sample-revision.json"
    brief_path.write_bytes(raw)
    (files / "sourcing_plans" / "plan.json").write_text(json.dumps({
        "plan_id": "fixture-plan", "search_brief": "../search_briefs/sample-revision.json",
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "ashby", "company": "Fixture", "board": "acme"}],
    }))
    registry = ProductionSourceRegistry.model_validate({
        "registry_id": "fixture", "target_universe_git_blob_sha": "a"*40,
        "health_manifest_sha256": "a"*64, "health_evidence_updated_at": now.isoformat(),
        "target_counts_by_source": {"ashby": 1},
        "targets": [{"target_identity": "ashby:acme", "source": "ashby",
                     "coordinates": {"board": "acme"}, "company_hint": "Fixture"}],
    })
    registry_bytes = registry.model_dump_json().encode()
    (files / "source_registries" / "production_active_v1.json").write_bytes(registry_bytes)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(files / "sourcing_plans"))
    binding = Binding(brief.client_id, "primary-jobs", "fixture-plan", "file", brief_path.stem,
                      hashlib.sha256(raw).hexdigest())
    from dataclasses import asdict
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))
    monkeypatch.setattr(manual_yield, "_US_TAB", hashlib.sha256(b"fixture-sheet:17").hexdigest())
    physical = []

    def controlled(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(_LOCAL_DB, **kwargs)

    def admitted():
        return SequentialCountedRepositorySession(controlled_connector=controlled, database_url=_LOCAL_DB,
                                                   row_factory=dict_row, clock=lambda: datetime.now(UTC),
                                                   deadline=deadline, max_leases=64)

    gateway = Gateway()
    gateway.rows = [["Role", "Company", "URL", "Description"]]
    with admitted():
        repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
        destination = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=brief.client_id, destination_id=binding.destination_id, display_name="Fixture",
            spreadsheet="fixture-sheet", tab_name="Jobs",
            column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL",
                            "Job Description": "Description"}, gateway=gateway,
        )
        profiles = ClientDeliveryProfileStore(repo)
        profile = profiles.upsert(client_id=brief.client_id, destination_id=destination.destination_id,
                                  sourcing_plan_id=binding.plan_id, daily_quota=2 if scheduled else 1, timezone="UTC",
                                  status="active", delivery_mode="auto")
    intent = pilot.DirectNativePilotApproval(
        brief.client_id, delivery_profile_control_id(brief.client_id, destination.destination_id),
        destination.destination_id, destination.config_sha256, destination.spreadsheet_id, destination.sheet_id,
        recurring_profile_control_sha256(profile, destination.config_sha256), binding.plan_id,
        binding.revision, binding.digest, hashlib.sha256(registry_bytes).hexdigest(), "acme", now, deadline,
    )
    scope = pilot.DirectNativePilotScope(
        "fixture-org", "withered-sound-28731894", "123", "b"*40, "c"*64,
        pilot._digest(asdict(intent)), "d"*64, now, deadline, 1_000_000, "e"*64, "f"*64,
    )
    receipt = pilot.ConsumedProviderPilot(scope, "a"*64, now, str(uuid4()))
    calls = []
    row = _row(1, publishedAt=(now-timedelta(hours=1)).isoformat())

    def employer(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        assert str(request.url) == row["applyUrl"]
        return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})

    client_type = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(employer),
                                                                    trust_env=False, follow_redirects=False))
    monkeypatch.setattr(headcount_hourly_session, "_direct_client", lambda *_: True)

    def fake_gateway(*, registration, authorize_write, approved_link):
        assert registration.config_sha256 == destination.config_sha256
        assert approved_link == row["applyUrl"]
        gateway._append_attempted = False
        append = gateway.append_table_rows
        def checked_append(spreadsheet, tab, rows):
            authorize_write()
            assert not gateway._append_attempted
            gateway._append_attempted = True
            return append(spreadsheet, tab, rows)
        gateway.append_table_rows = checked_append
        return gateway

    monkeypatch.setattr(managed_receipt_release, "GoogleSheetsGateway", fake_gateway)
    physical.clear()
    if scheduled:
        from test_scheduled_delivery import RUN, meter, signed_env

        from job_scout import scheduled_delivery as schedule
        from job_scout.neon_project_meter import FreePlanObservation
        from job_scout.storage.daily_batches import DailyBatchStore

        events = []
        run = replace(RUN, verified_at=now, original_hour=now.replace(minute=0, second=0, microsecond=0))
        env = signed_env(now, intent)
        env.update(JOBSIFT_DELIVERY_DSN=_LOCAL_DB, JOBSIFT_DELIVERY_GOOGLE_JSON="{}")
        monkeypatch.setattr(schedule, "verify_recurring_run", lambda *args, **kw: run)
        monkeypatch.setattr(schedule, "_literal_dial", lambda *_: None)
        monkeypatch.setattr(schedule, "_validate_google_service_account", lambda *_: events.append("binding"))
        monkeypatch.setattr(pilot, "_binding_digest", lambda _: "a"*64)
        monkeypatch.setattr(pilot, "read_free_plan_observation",
                            lambda *a, **kw: FreePlanObservation("fixture-org", now))

        def observe(*args, **kw):
            assert kw["expected_provider_cap_bytes"] == 4_000_000_000
            events.append("meter")
            return meter(scope, now)

        def claim(self, actual, observation, plan, at):
            assert self._authorize(actual, self._approval)
            events.append("claim")
            return pilot.ConsumedProviderPilot(actual, pilot._observation_digest(observation, plan),
                                               at, str(uuid4()))

        class LocalTransport:
            counters = (1, 22, 33)

            def __init__(self, **kw):
                assert kw["scope"].max_bytes == 1_000_000

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __call__(self, **kw):
                events.append("database")
                return controlled(**kw)

        journal_reads = []
        original = DailyBatchStore.export_journal

        def capture(self, *args, **kw):
            pair = original(self, *args, **kw)
            journal_reads.append(pair)
            capture.target = (args, kw)
            return pair

        monkeypatch.setattr(DailyBatchStore, "export_journal", capture)
        monkeypatch.setattr(pilot, "read_project_transfer_observation", observe)
        monkeypatch.setattr(schedule._HourClaim, "__call__", claim)
        monkeypatch.setattr(pilot, "_ProviderPilotTransport", LocalTransport)
        result = schedule.run_scheduled(env, clock=lambda: now)
        assert events == ["meter", "claim", "binding", "database"]
        assert result == {"confirmed_rows": 1, "append_attempts": 1, "replay_appends": 0,
                          "employer_requests": 2, "counted_transport_bytes": 55,
                          "provider_reported_transfer_bytes": 42}
        assert journal_reads[0] == (None, None)
        before, after = journal_reads[-1]
        assert before and after and before != after
        assert len(physical) == 1 and len(calls) == 2 and gateway.appends == 1
        assert len(gateway.rows) == 2 and gateway.rows[-1][3] == row["descriptionPlain"]
        original_rows = [r.copy() for r in gateway.rows]
        now += timedelta(hours=1)
        run = replace(run, run_id=124, original_hour=run.original_hour+timedelta(hours=1), verified_at=now)
        env["GITHUB_RUN_ID"] = "124"
        again = schedule.run_scheduled(env, clock=lambda: now)
        assert events == ["meter", "claim", "binding", "database"] * 2
        assert again["confirmed_rows"] == again["append_attempts"] == again["replay_appends"] == 0
        assert len(physical) == 2 and calls[2] == calls[0]
        assert gateway.rows == original_rows and gateway.appends == 1
        with admitted():
            store = DailyBatchStore(PostgresRepository(_LOCAL_DB, initialized_only=True), initialize=False)
            args, kw = capture.target
            assert original(store, *args, **kw) == (before, after)
        return
    session = admitted()
    with session:
        repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
        result = pilot._run_direct_native_pilot(repo, scope, intent, receipt, clock=lambda: datetime.now(UTC),
                                                authorize=lambda s, a: s == scope and a == intent)
        assert result == {"confirmed_rows": 1, "append_attempts": 1, "replay_appends": 0, "employer_requests": 2}
        assert session._leases <= 64
    assert len(physical) == 1 and len(calls) == 2 and gateway.appends == 1
    assert gateway.rows[-1][3].strip()
