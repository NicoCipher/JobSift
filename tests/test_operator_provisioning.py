from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_job34_europe_matcher import NOW as EUROPE_FIXTURE_NOW
from test_job34_europe_matcher import collect as collect_greenhouse
from test_matcher import make_job

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import MatchDecision
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore, OperatorProvisioningStore
from job_scout.operator_provisioning import (
    CriteriaPayload,
    _encrypt_result,
    health_check,
    inspect_sheet,
    process_request,
    propose_mapping,
)
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class FakeSheet:
    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "sheet123456"
        return [
            {"sheet_id": 17, "title": "Jobs"},
            {"sheet_id": 18, "title": "Archive"},
        ]

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("sheet123456", "Jobs")
        return [["Role", "Company", "URL", "Source", "Notes"]]


def create_payload():
    return {
        "client_name": "Acme Software",
        "criteria": {
            "role_titles": ["Software Engineer", "Backend Developer"],
            "country": "US",
            "work_modes": ["remote"],
            "exclusions": ["Director"],
            "preferred_terms": ["Python"],
            "freshness_hours": 72,
        },
        "daily_limit": 250,
        "delivery_mode": "review",
        "timezone": "America/New_York",
        "sheet": {
            "url": "https://docs.google.com/spreadsheets/d/sheet123456/edit",
            "tab": "Jobs",
            "column_mapping": {
                "Job Title": "Role",
                "Company Name": "Company",
                "Job Link": "URL",
                "Job Platform": "Source",
            },
        },
    }


def test_sheet_inspection_proposes_required_mapping():
    inspection = inspect_sheet(
        sheet_url="https://docs.google.com/spreadsheets/d/sheet123456/edit",
        tab="Jobs",
        gateway=FakeSheet(),
    )

    assert inspection["tabs"] == ["Jobs", "Archive"]
    assert inspection["headers"] == ["Role", "Company", "URL", "Source", "Notes"]
    assert inspection["proposed_mapping"] == {
        "Job Title": "Role",
        "Company Name": "Company",
        "Job Link": "URL",
        "Job Platform": "Source",
    }
    assert inspection["missing_required_fields"] == []
    assert propose_mapping(["Position", "Employer", "Apply Link"]) == {
        "Job Title": "Position",
        "Company Name": "Employer",
        "Job Link": "Apply Link",
    }


def test_create_client_persists_sheet_brief_and_active_profile(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    request_id = str(uuid4())

    result = process_request(
        repo,
        request_id=request_id,
        operation="create_client",
        payload=create_payload(),
        gateway=FakeSheet(),
    )

    request = OperatorProvisioningStore(repo).get(request_id)
    assert request is not None
    assert request.state == "completed"
    assert result["client_name"] == "Acme Software"
    assert result["sheet_status"] == "ready"
    assert result["delivery_mode"] == "review"
    assert result["daily_limit"] == 250

    clients = OperatorClientStore(repo).list()
    assert len(clients) == 1
    client = clients[0]
    assert client.display_name == "Acme Software"
    assert client.brief.target_roles == ["Software Engineer", "Backend Developer"]
    assert client.brief.target_market.countries == {"United States"}
    assert client.brief.target_market.unknown_policy == "review"
    assert client.brief.work_mode.modes == {"remote"}
    assert client.brief.work_mode.unknown_policy == "review"
    assert client.brief.posting_freshness.max_age_hours == 72
    assert client.brief.posting_freshness.unknown_policy == "reject"
    assert client.brief.avoid_terms == ["Director"]
    assert client.brief.preferred_terms == ["Python"]

    destination = ClientSheetDestinationStore(repo).get(
        client.client_id,
        client.destination_id,
    )
    assert destination.status == "ready"
    assert destination.sheet_id == 17
    assert destination.column_mapping["Job Link"] == "URL"

    profile = ClientDeliveryProfileStore(repo).get(
        client.client_id,
        client.destination_id,
    )
    assert profile.status == "active"
    assert profile.delivery_mode == "review"
    assert profile.daily_quota == 250
    assert profile.timezone == "America/New_York"
    assert profile.sourcing_plan_id == client.sourcing_plan_id


def test_create_client_retry_returns_same_completed_result(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    request_id = str(uuid4())
    payload = create_payload()

    first = process_request(
        repo,
        request_id=request_id,
        operation="create_client",
        payload=payload,
        gateway=FakeSheet(),
    )
    second = process_request(
        repo,
        request_id=request_id,
        operation="create_client",
        payload=payload,
        gateway=FakeSheet(),
    )

    assert second == first
    assert len(OperatorClientStore(repo).list()) == 1


def test_create_client_rolls_back_activation_if_request_completion_loses_race(
    tmp_path,
    monkeypatch,
):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    request_id = str(uuid4())

    original_connect = repo.connect

    class WrappedConnection:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def execute(self, sql, params=()):
            if (
                "UPDATE operator_provisioning_requests" in sql
                and "state='completed'" in sql
            ):
                self.inner.execute(sql, params)

                class LostRace:
                    rowcount = 0

                return LostRace()
            return self.inner.execute(sql, params)

    @contextmanager
    def connect():
        with original_connect() as connection:
            yield WrappedConnection(connection)

    monkeypatch.setattr(repo, "connect", connect)

    with pytest.raises(ValueError, match="could not be validated"):
        process_request(
            repo,
            request_id=request_id,
            operation="create_client",
            payload=create_payload(),
            gateway=FakeSheet(),
        )

    with original_connect() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM operator_clients"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM client_delivery_profiles"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM client_sheet_destinations"
            ).fetchone()[0]
            == 0
        )


def test_create_client_rejects_changed_payload_for_same_request_id(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    request_id = str(uuid4())
    payload = create_payload()
    process_request(
        repo,
        request_id=request_id,
        operation="create_client",
        payload=payload,
        gateway=FakeSheet(),
    )
    changed = create_payload()
    changed["daily_limit"] = 251

    with pytest.raises(ValueError, match="payload changed"):
        process_request(
            repo,
            request_id=request_id,
            operation="create_client",
            payload=changed,
            gateway=FakeSheet(),
        )


def test_create_client_rejects_daily_limit_above_product_ceiling(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    payload = create_payload()
    payload["daily_limit"] = 2001

    with pytest.raises(ValueError):
        process_request(
            repo,
            request_id=str(uuid4()),
            operation="create_client",
            payload=payload,
            gateway=FakeSheet(),
        )



def test_create_client_rejects_freshness_above_72_hours(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    payload = create_payload()
    payload["criteria"]["freshness_hours"] = 73

    with pytest.raises(ValueError):
        process_request(
            repo,
            request_id=str(uuid4()),
            operation="create_client",
            payload=payload,
            gateway=FakeSheet(),
        )



class FakeCredentials:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.refreshed = False

    def refresh(self, request):
        self.refreshed = True
        if self.fail:
            raise RuntimeError("private credential detail")


class FakeHealthGateway:
    def __init__(self, *, fail: bool = False):
        self.credentials = FakeCredentials(fail=fail)
        self.session = SimpleNamespace(credentials=self.credentials)


class FakeDatabaseConnection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql):
        assert sql == "SELECT 1"
        return self

    def fetchone(self):
        return (1,)


def fake_database_connect(url, *, connect_timeout, options):
    assert url == "postgresql://test"
    assert connect_timeout == 8
    assert options == "-c default_transaction_read_only=on"
    return FakeDatabaseConnection()


def test_backend_health_check_verifies_database_and_google_auth():
    gateway = FakeHealthGateway()

    result = health_check(
        "postgresql://test",
        gateway,
        database_connect=fake_database_connect,
        request_factory=lambda: object(),
    )

    assert result["database_status"] == "connected"
    assert result["google_auth_status"] == "authenticated"
    assert gateway.credentials.refreshed is True
    assert result["checked_at"]


def test_backend_health_check_returns_safe_google_auth_failure():
    from job_scout.operator_provisioning import ProvisioningFailure

    gateway = FakeHealthGateway(fail=True)

    with pytest.raises(ProvisioningFailure) as raised:
        health_check(
            "postgresql://test",
            gateway,
            database_connect=fake_database_connect,
            request_factory=lambda: object(),
        )

    assert raised.value.code == "GOOGLE_AUTH_FAILED"
    assert "private credential detail" not in str(raised.value)


def test_backend_health_check_reports_database_failure_without_google_call():
    from job_scout.operator_provisioning import ProvisioningFailure

    gateway = FakeHealthGateway()

    def unavailable_database(url, *, connect_timeout, options):
        raise OSError("private database detail")

    with pytest.raises(ProvisioningFailure) as raised:
        health_check(
            "postgresql://test",
            gateway,
            database_connect=unavailable_database,
            request_factory=lambda: object(),
        )

    assert raised.value.code == "DATABASE_UNAVAILABLE"
    assert "private database detail" not in str(raised.value)
    assert gateway.credentials.refreshed is False


def test_provisioning_result_envelope_hides_private_result_fields(monkeypatch):
    raw_key = bytes(range(32))
    encoded_key = base64.urlsafe_b64encode(raw_key).rstrip(b"=").decode()
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", encoded_key)
    private_result = {
        "request_id": str(uuid4()),
        "operation": "inspect_sheet",
        "result": {
            "tabs": ["Private Jobs"],
            "headers": ["Secret Role", "Private Company"],
            "selected_tab": "Private Jobs",
        },
    }

    envelope = _encrypt_result(private_result)

    assert envelope.startswith("v1.")
    assert "Private Jobs" not in envelope
    assert "Secret Role" not in envelope
    version, iv_raw, ciphertext_raw, tag_raw = envelope.split(".")
    assert version == "v1"

    def decode(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    plaintext = AESGCM(raw_key).decrypt(
        decode(iv_raw),
        decode(ciphertext_raw) + decode(tag_raw),
        None,
    )
    assert b"Private Jobs" in plaintext
    assert b"Secret Role" in plaintext

@pytest.mark.parametrize(("wire", "expected"), [
    ({"country": "US"}, {"United States"}),
    ({"country": "PL"}, {"Poland"}),
    ({"countries": ["PL", "DE", "pl"]}, {"Poland", "Germany"}),
])
def test_created_client_matches_explicit_country_names(tmp_path, wire, expected):
    repo = SQLiteRepository(tmp_path / "job34-country.db")
    payload = create_payload()
    payload["criteria"].pop("country")
    payload["criteria"].update(wire)
    process_request(repo, request_id=str(uuid4()), operation="create_client", payload=payload,
                    gateway=FakeSheet())
    client, = OperatorClientStore(repo).list()
    for observed in expected:
        result = match_job(make_job(title="Software Engineer", eligible_countries={observed}), client.brief)
        assert result.decision is MatchDecision.STRONG_MATCH
    assert client.brief.target_market.countries == expected
    assert match_job(make_job(title="Software Engineer", eligible_countries={"Canada"}), client.brief).decision is (
        MatchDecision.REJECT
    )
    assert match_job(make_job(title="Software Engineer", eligible_countries=set(), country=None), client.brief).decision is (
        MatchDecision.NEEDS_REVIEW
    )

@pytest.mark.parametrize("wire", [
    {"country": "US", "countries": ["PL"]}, {"countries": []}, {"country": "ZZ"},
    {"countries": ["EU"]}, {"countries": ["POLAND"]}, {"countries": ["PL"] * 65},
    {"country": "USextra"}, {"countries": ["PL", None]}, {"country": None}, {},
])
def test_rejects_unknown_malformed_or_ambiguous_country_input(wire):
    criteria = create_payload()["criteria"]
    criteria.pop("country")
    with pytest.raises(ValueError):
        CriteriaPayload.model_validate(criteria | wire)


@pytest.mark.parametrize(("legacy_code", "observed"), [
    ("US", "United States"), ("PL", "Poland"),
])
def test_legacy_country_code_brief_matches_without_mutating_saved_data(tmp_path, legacy_code, observed):
    repo = SQLiteRepository(tmp_path / "legacy-code.db")
    process_request(repo, request_id=str(uuid4()), operation="create_client",
                    payload=create_payload(), gateway=FakeSheet())
    client, = OperatorClientStore(repo).list()
    brief = client.brief.model_copy(update={
        "target_market": client.brief.target_market.model_copy(update={"countries": {legacy_code}}),
    })
    assert match_job(make_job(title="Software Engineer", eligible_countries={observed}), brief).decision is (
        MatchDecision.STRONG_MATCH
    )
    assert brief.target_market.countries == {legacy_code}
    assert match_job(make_job(title="Software Engineer", location_text="Remote, EMEA", eligible_countries=set()), brief).decision is (
        MatchDecision.NEEDS_REVIEW
    )
    assert match_job(make_job(title="Software Engineer", eligible_countries={"CA"}), brief).decision is MatchDecision.REJECT

def test_multi_country_onboarding_collects_and_prepares_exact_named_greenhouse_jobs(tmp_path):
    repo = SQLiteRepository(tmp_path / "greenhouse-country-prepare.db")
    payload = create_payload()
    payload["criteria"].pop("country")
    payload["criteria"]["countries"] = ["PL", "DE"]
    payload["criteria"]["preferred_terms"] = ["software"]
    process_request(repo, request_id=str(uuid4()), operation="create_client",
                    payload=payload, gateway=FakeSheet())
    client, = OperatorClientStore(repo).list()
    assert client.brief.target_market.countries == {"Poland", "Germany"}

    # Same provider-shaped path for each; titles, locations and dates below are
    # synthetic replay controls, not current live listing claims.
    cases = [
        (99001, "Remote, Poland", "Poland", MatchDecision.STRONG_MATCH, EUROPE_FIXTURE_NOW),
        (99002, "Remote, Germany", "Germany", MatchDecision.STRONG_MATCH, EUROPE_FIXTURE_NOW),
        (99003, "Remote, EMEA", None, MatchDecision.NEEDS_REVIEW, EUROPE_FIXTURE_NOW),
        (99004, "Remote, DE", None, MatchDecision.NEEDS_REVIEW, EUROPE_FIXTURE_NOW),
        (99005, "Wilmington, DE", "United States", MatchDecision.REJECT, EUROPE_FIXTURE_NOW),
        (99006, "Hybrid, Germany", "Germany", MatchDecision.REJECT, EUROPE_FIXTURE_NOW),
        (99007, "Remote, Germany", "Germany", MatchDecision.STRONG_MATCH,
         EUROPE_FIXTURE_NOW - timedelta(hours=72, seconds=1)),
        (99008, "Remote, Germany", "Germany", MatchDecision.STRONG_MATCH, None),
        (99009, "Berlin", None, MatchDecision.REJECT, EUROPE_FIXTURE_NOW),
        (99010, "Remote, United States", "United States", MatchDecision.REJECT, EUROPE_FIXTURE_NOW),
        (99011, "Remote, Georgia", None, MatchDecision.NEEDS_REVIEW, EUROPE_FIXTURE_NOW),
    ]
    job_ids, expected_ids = [], set()
    for n, location, country, decision, published in cases:
        job = collect_greenhouse(
            n, alias_of=8977395002, unique_url=True, title=f"Software Engineer, Fixture {n}",
            location=location, published=published,
        )
        assert job.country == country, location
        match = match_job(job, client.brief)
        if n == 99009:
            # Bare city is not geographic proof. Unknown work mode may be
            # reviewable rather than rejected in generic onboarding.
            assert match.decision in {MatchDecision.REJECT, MatchDecision.NEEDS_REVIEW}
        else:
            assert match.decision is decision, location
        repo.upsert_job(job)
        repo.save_match(match)
        job_ids.append(job.id)
        if n in {99001, 99002}:
            expected_ids.add(job.id)

    dest = ClientSheetDestinationStore(repo).get(client.client_id, client.destination_id)
    ids = tuple(job_ids)
    prepared = prepare_daily_batch(repository=repo, request=DailyBatchRequest(
        client_id=client.client_id, destination=dest.logical_uri, destination_id=dest.destination_id,
        destination_config_sha256=dest.config_sha256, idempotency_key="country-proof",
        requested_quota=10, evidence_scope_id="country-proof", evaluation_id="country-proof",
        candidate_job_ids=ids, evidence_sha256=DailyBatchStore(repo).evidence_digest(
            client.client_id, ids,
        ),
        max_posting_age_hours=client.brief.posting_freshness.max_age_hours,
        unknown_posting_age_policy=client.brief.posting_freshness.unknown_policy,
        freshness_evaluated_at=EUROPE_FIXTURE_NOW,
    ))
    assert {item.representative_job_id for item in prepared.items} == expected_ids
    assert prepared.counts.stale_posting_suppressed_groups == 1
    assert prepared.counts.unknown_age_suppressed_groups == 1


def test_worker_cannot_relabel_completed_inspection_as_create_client(tmp_path, monkeypatch, capsys):
    import json
    import socket

    from job_scout import operator_provisioning as worker

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    repo = SQLiteRepository(tmp_path / "operation-binding.sqlite3")
    request_id, control_id = str(uuid4()), str(uuid4())
    payload = tmp_path / "fixture-payload.json"
    payload.write_text(json.dumps({
        "sheet_url": "https://docs.google.com/spreadsheets/d/sheet123456/edit",
        "tab": "Jobs",
    }))
    monkeypatch.setenv("JOBSIFT_PROVISION_REQUEST_ID", request_id)
    monkeypatch.setenv("JOBSIFT_CONTROL_REQUEST_ID", control_id)
    monkeypatch.setenv("JOBSIFT_PROVISION_OPERATION", "inspect_sheet")
    monkeypatch.setenv("JOBSIFT_PROVISION_PAYLOAD_FILE", str(payload))
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(b"s" * 32).decode())
    monkeypatch.setattr(worker, "create_repository", lambda _: repo)
    monkeypatch.setattr(worker, "GoogleSheetsGateway", FakeSheet)
    worker.main()
    first = capsys.readouterr().out
    assert first.startswith("JOBSIFT_PROVISION_RESULT_CIPHERTEXT=")
    assert "sheet123456" not in first
    completed = OperatorProvisioningStore(repo).get(request_id)
    assert completed.operation == "inspect_sheet" and completed.state == "completed"

    class NoRepeatSheet:
        def __getattr__(self, name):
            raise AssertionError("a completed request must not contact the Sheet again")

    monkeypatch.setattr(worker, "GoogleSheetsGateway", NoRepeatSheet)
    worker.main()
    assert capsys.readouterr().out.startswith("JOBSIFT_PROVISION_RESULT_CIPHERTEXT=")
    monkeypatch.setenv("JOBSIFT_PROVISION_OPERATION", "create_client")
    with pytest.raises(SystemExit) as conflict:
        worker.main()
    assert conflict.value.code == 1
    output = capsys.readouterr().out.strip()
    marker = "JOBSIFT_PROVISION_ERROR="
    assert output.startswith(marker) and "JOBSIFT_PROVISION_RESULT_CIPHERTEXT=" not in output
    result = json.loads(output.removeprefix(marker))
    assert result["code"] == "REQUEST_OPERATION_CONFLICT"
    assert result["request_id"] == request_id and result["control_request_id"] == control_id
    assert result["operation"] == "create_client"
    assert "sheet123456" not in output
    assert OperatorProvisioningStore(repo).get(request_id) == completed
    assert not OperatorClientStore(repo).list()


@pytest.mark.parametrize("prior_state", ["queued", "failed"])
def test_operation_binding_conflict_cannot_claim_existing_request(tmp_path, prior_state):
    from job_scout.operator_provisioning import ProvisioningFailure

    repo = SQLiteRepository(tmp_path / "operator-binding.sqlite3")
    store = OperatorProvisioningStore(repo)
    key, payload = str(uuid4()), create_payload()
    store.create(request_id=key, operation="inspect_sheet", payload=payload)
    if prior_state == "failed":
        store.claim(key)
        store.fail(key, code="FIXTURE", message="Synthetic prior failure.")
    saved = store.get(key)
    with pytest.raises(ProvisioningFailure) as conflict:
        process_request(repo, request_id=key, operation="create_client", payload=payload, gateway=FakeSheet())
    assert conflict.value.code == "REQUEST_OPERATION_CONFLICT"
    assert store.get(key) == saved
    assert not OperatorClientStore(repo).list()
