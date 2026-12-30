import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest
from test_client_sheet_destinations import FakeClientSheet
from test_daily_batch import history
from test_postgres_integration import _bootstrap_schema

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import (
    BatchConflict,
    DailyBatchRequest,
    RetryableDestinationConflict,
)
from job_scout.domain.models import Job, SearchBrief
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.sqlite import SQLiteRepository

EU = "europe_software_remote_v1"
US = "nicocipher"
NOW = datetime.now(UTC)
COLUMNS = {"Job Title": "Role", "Company Name": "Company", "Job Link": "URL",
           "Status": "Stage", "Batch ID": "Batch"}


@pytest.fixture(params=["sqlite", "postgres"])
def repo(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteRepository(tmp_path / "job34.db")
        return
    url = os.getenv("JOBSIFT_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("disposable PostgreSQL not available")
    import psycopg
    from psycopg import sql

    name = f"job34_{uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    test_url = urlunsplit(urlsplit(url)._replace(path=f"/{name}"))
    try:
        _bootstrap_schema(test_url)
        yield PostgresRepository(test_url)
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


class Sheet(FakeClientSheet):
    def __init__(self, region):
        super().__init__()
        self.sheet_id = 100 + len(region)
        self.spreadsheet = f"fake-{region}"

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == self.spreadsheet
        return [{"sheet_id": self.sheet_id, "title": self.title}]

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == (self.spreadsheet, self.title)
        return [row.copy() for row in self.values]

    def append_table_rows(self, spreadsheet_id, tab, rows):
        assert (spreadsheet_id, tab) == (self.spreadsheet, self.title)
        self.append_calls += 1
        self.values.extend([row.copy() for row in rows])
        if self.uncertain:
            self.uncertain = False
            raise OSError("response lost after commit")


def destination(repo, client, sheet):
    return ClientSheetDestinationStore(repo).register_google_sheet(
        client_id=client, destination_id=sheet.spreadsheet, display_name="Fixture",
        spreadsheet=sheet.spreadsheet, tab_name=sheet.title, column_mapping=COLUMNS, gateway=sheet,
    )


def posting(identity, countries, *, age=2, remote="remote"):
    url = f"https://job-boards.greenhouse.io/fixture/jobs/{identity}"
    return Job(
        id=f"job-{identity}", source="greenhouse", source_job_id=str(identity),
        source_board_id="fixture", employer_id="fixture", title="Backend Engineer",
        company="Fixture", description_text=f"Develop backend software for division {identity}.",
        job_url=url, canonical_url=url, apply_url=url, remote_status=remote,
        eligible_countries=set(countries), posted_at=NOW - timedelta(hours=age),
        discovered_at=NOW, last_seen_at=NOW, content_fingerprint=str(identity),
    )


def prepare(repo, dest, key, jobs, *, source_failures=()):
    countries = {"Poland"} if dest.client_id == EU else {"United States"}
    brief = SearchBrief.model_validate({
        "client_id": dest.client_id, "target_roles": ["Backend Engineer"],
        "target_market": {"countries": countries, "intent": "must", "unknown_policy": "reject"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
    })
    for job in jobs:
        repo.upsert_job(job)
        repo.save_match(match_job(job, brief))
    ids = tuple(job.id for job in jobs)
    store = DailyBatchStore(repo)
    request = DailyBatchRequest(
        client_id=dest.client_id, destination=dest.logical_uri, destination_id=dest.destination_id,
        destination_config_sha256=dest.config_sha256, idempotency_key=key, requested_quota=5,
        evidence_scope_id="fake", evaluation_id="fake", candidate_job_ids=ids,
        evidence_sha256=store.evidence_digest(dest.client_id, ids),
        source_failures=source_failures,
        max_jobs_per_employer_per_batch=2, max_posting_age_hours=72, freshness_evaluated_at=NOW, unknown_posting_age_policy="reject",
    )
    return prepare_daily_batch(repository=repo, request=request)


def publish(repo, result, sheet):
    return finalize_daily_batch(repository=repo, batch_id=result.batch_id, sheets_gateway=sheet)


@pytest.mark.parametrize("winner", [US, EU])
def test_exact_same_role_blocked_across_regions_even_if_both_already_prepared(repo, winner):
    us, eu, unrelated = Sheet("us"), Sheet("europe"), Sheet("unrelated")
    us_dest, eu_dest, other_dest = (
        destination(repo, client, sheet) for client, sheet in
        ((US, us), (EU, eu), ("unrelated", unrelated))
    )
    job = posting(501, ["Poland", "United States"])
    us_batch = prepare(repo, us_dest, "us", [job])
    eu_batch = prepare(repo, eu_dest, "eu", [job])
    assert us_batch.selected_count == eu_batch.selected_count == 1
    first, second = (
        ((us_batch, us, us_dest), (eu_batch, eu, eu_dest)) if winner == US else
        ((eu_batch, eu, eu_dest), (us_batch, us, us_dest))
    )
    assert publish(repo, first[0], first[1]).status == "delivered"
    assert publish(repo, second[0], second[1]).status == "failed"
    assert second[1].append_calls == 0
    assert prepare(repo, second[2], "peer-fresh", [job]).selected_count == 0
    assert prepare(repo, other_dest, "unrelated", [job]).selected_count == 1


def test_lost_reply_holds_peer_then_reconciles_without_retry(repo):
    us, eu = Sheet("us"), Sheet("europe")
    us_dest, eu_dest = destination(repo, US, us), destination(repo, EU, eu)
    job = posting(502, ["Poland", "United States"])
    us_batch = prepare(repo, us_dest, "us", [job])
    eu_batch = prepare(repo, eu_dest, "eu", [job])
    us.uncertain = True
    assert publish(repo, us_batch, us).status == "failed"
    with pytest.raises(RetryableDestinationConflict, match="overlapping uncertain append"):
        publish(repo, eu_batch, eu)
    assert publish(repo, us_batch, us).status == "delivered"
    assert us.append_calls == 1
    assert eu.append_calls == 0
    assert prepare(repo, eu_dest, "eu-fresh", [job]).selected_count == 0


def test_profile_quota_allows_only_confirmed_lost_reply_recovery_at_zero_remaining(repo):
    sheet = Sheet("us")
    dest = destination(repo, US, sheet)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(client_id=US, destination_id=dest.destination_id,
                           sourcing_plan_id="fixture", daily_quota=1, status="active",
                           delivery_mode="review", timezone="Africa/Lagos")
    job = posting(9901, ["United States"])
    batch = prepare(repo, dest, "quota-lost-response", [job])
    assert batch.selected_count == 1
    assert store.guard_batch_release(profile, batch.batch_id, gateway=sheet)[2] == 1
    sheet.uncertain = True
    assert publish(repo, batch, sheet).status == "failed"
    # The real profile release guard observes the committed row, so remaining
    # becomes zero. Exact after-image recovery is still allowed, without append.
    failed, _, remaining = store.guard_batch_release(profile, batch.batch_id, gateway=sheet)
    assert failed.status == "failed" and remaining == 0
    assert publish(repo, batch, sheet).status == "delivered"
    assert store.delivered_today(profile) == 1
    assert store.remaining_today(profile) == 0
    assert store.guard_batch_release(profile, batch.batch_id, gateway=sheet)[0].status == "delivered"
    assert sheet.append_calls == 1 and len(sheet.values) == 2
    assert prepare(repo, dest, "quota-repeat", [job]).selected_count == 0


def test_journal_reconciliation_reads_only_digests_after_loading_batch(repo, monkeypatch):
    sheet = Sheet("us")
    dest = destination(repo, US, sheet)
    failures = tuple(
        f"workday:fixture-employer-{n:04}: detail request timed out"
        for n in range(400)
    )
    batch = prepare(
        repo, dest, "journal-projection", [posting(1991, ["United States"])],
        source_failures=failures,
    )
    sheet.uncertain = True
    assert publish(repo, batch, sheet).status == "failed"

    digests_sql = (
        "SELECT export_before_sha256,export_after_sha256 FROM daily_batches WHERE batch_id=?"
    )
    with repo.connect() as c:
        baseline = dict(c.execute(
            "SELECT * FROM daily_batches WHERE batch_id=?", (batch.batch_id,),
        ).fetchone())
        projected = dict(c.execute(digests_sql, (batch.batch_id,)).fetchone())

    def serialized_bytes(record):
        return len(json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    assert projected == {key: baseline[key] for key in projected}
    assert projected["export_before_sha256"] != projected["export_after_sha256"]
    assert serialized_bytes(projected) == 180
    assert serialized_bytes(baseline) > 20_000
    print(f"journal SQL result compact UTF-8 JSON: {serialized_bytes(baseline)} -> "
          f"{serialized_bytes(projected)} bytes")

    queries = []
    real_connect = repo.connect

    class TracedConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, params=()):
            queries.append(sql)
            return self.connection.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    @contextmanager
    def traced_connect(*args, **kwargs):
        with real_connect(*args, **kwargs) as connection:
            yield TracedConnection(connection)

    monkeypatch.setattr(repo, "connect", traced_connect)
    result = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet,
        expected_generation_id=batch.generation_id, reconcile_only=True,
    )
    assert queries.count(digests_sql) == 1
    assert result.status == "delivered"
    assert result.generation_id == batch.generation_id
    assert result.request == batch.request
    assert result.items == batch.items
    assert sheet.append_calls == 1


def test_paused_europe_profile_strict_brief_quota_and_shared_history(repo):
    eu = Sheet("europe")
    dest = destination(repo, EU, eu)
    controls = ClientDeliveryProfileStore(repo)
    controls.upsert(
        client_id=EU, destination_id=dest.destination_id, sourcing_plan_id=EU,
        daily_quota=10, status="paused", delivery_mode="review", timezone="Africa/Lagos",
    )
    assert controls.get(EU, dest.destination_id).status == "paused"
    assert not controls.active()
    jobs = [posting(n, ["Poland"]) for n in (503, 504, 505)]
    rejected = [posting(506, ["United States"]), posting(507, ["Poland"], age=73),
                posting(508, ["Poland"], remote="hybrid")]
    prior = posting(509, ["Poland"])
    history(repo, prior, client=US)
    result = prepare(repo, dest, "strict", jobs + rejected + [prior])
    assert result.selected_count == 2
    assert {item.representative_job_id for item in result.items} <= {job.id for job in jobs}
    with pytest.raises(BatchConflict, match="paused"):
        controls.guard_batch_release(controls.get(EU, dest.destination_id), result.batch_id, gateway=eu)
    assert eu.append_calls == 0

def test_simultaneous_paired_publish_sends_one_append(repo):
    us, eu = Sheet("us"), Sheet("europe")
    job = posting(510, ["Poland", "United States"])
    us_batch = prepare(repo, destination(repo, US, us), "us-race", [job])
    eu_batch = prepare(repo, destination(repo, EU, eu), "eu-race", [job])
    start = Barrier(2)

    def try_publish(batch, sheet):
        start.wait(timeout=5)
        try:
            return publish(repo, batch, sheet).status
        except RetryableDestinationConflict:
            return "held"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(try_publish, us_batch, us), pool.submit(try_publish, eu_batch, eu)]
        statuses = [future.result(timeout=15) for future in futures]
    assert statuses.count("delivered") == 1
    assert us.append_calls + eu.append_calls == 1

@pytest.mark.parametrize("refusal_at", [2, 3])
def test_paired_pre_send_refusal_clears_only_owned_unattempted_journal(repo, monkeypatch, refusal_at):
    eu = Sheet("europe")
    job = posting(511, ["Poland"])
    batch = prepare(repo, destination(repo, EU, eu), "eu-refusal", [job])
    original = DailyBatchStore._check_peer_uncertain
    calls = 0

    def refuse(c, result):
        nonlocal calls
        calls += 1
        if calls == refusal_at:
            raise RetryableDestinationConflict("simulated peer refusal before append")
        original(c, result)

    monkeypatch.setattr(DailyBatchStore, "_check_peer_uncertain", staticmethod(refuse))
    with pytest.raises(RetryableDestinationConflict, match="peer refusal before append"):
        publish(repo, batch, eu)
    assert calls == refusal_at
    assert eu.append_calls == 0
    assert DailyBatchStore(repo).export_journal(batch.batch_id) == (None, None)
    monkeypatch.setattr(DailyBatchStore, "_check_peer_uncertain", staticmethod(original))
    assert publish(repo, batch, eu).status == "delivered"
    assert eu.append_calls == 1


@pytest.mark.parametrize("client", [US, EU])
def test_paired_legacy_sheet_send_refused_before_access_but_delivered_readback_survives(
    repo, monkeypatch, client,
):
    job = posting(512, ["Poland", "United States"])
    dest = SimpleNamespace(
        client_id=client, logical_uri="gsheet://fake-sheet/Jobs",
        destination_id=None, config_sha256=None,
    )
    batch = prepare(repo, dest, "legacy-held", [job])
    gateway = Mock(side_effect=AssertionError("must not create gateway"))
    monkeypatch.setattr("job_scout.orchestration.daily_batch.GoogleSheetsGateway", gateway)
    with pytest.raises(RetryableDestinationConflict, match="registered client Sheet"):
        finalize_daily_batch(repository=repo, batch_id=batch.batch_id)
    no_callback = Mock(side_effect=AssertionError("must not call publisher"))
    store = DailyBatchStore(repo)
    with pytest.raises(RetryableDestinationConflict, match="registered client Sheet"):
        store.finalize(batch.batch_id, no_callback, no_callback, no_callback)
    no_callback.assert_not_called()
    assert store.export_journal(batch.batch_id) == (None, None)

    # A prior genuine legacy receipt can be read without accessing the worksheet.
    with repo.connect() as conn:
        conn.execute(
            "UPDATE daily_batches SET status='delivered',delivered_at=? WHERE batch_id=?",
            (NOW.isoformat(), batch.batch_id),
        )
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id).status == "delivered"
    gateway.assert_not_called()


@pytest.mark.parametrize('legacy_state', ['delivered', 'observed', 'uncertain'])
def test_registered_pair_respects_preexisting_legacy_sheet_history(repo, legacy_state):
    job = posting(513, ['Poland', 'United States'])
    legacy = SimpleNamespace(
        client_id=US, logical_uri='gsheet://former-us/Jobs',
        destination_id=None, config_sha256=None,
    )
    old = prepare(repo, legacy, 'legacy-history', [job])
    assert old.selected_count == 1
    with repo.connect() as conn:
        if legacy_state == 'delivered':
            conn.execute(
                'INSERT INTO group_deliveries(group_id,client_id,destination,job_id,exported_at) '
                'VALUES(?,?,?,?,?)',
                (old.items[0].delivery_group_id, US, legacy.logical_uri, job.id, NOW.isoformat()),
            )
        elif legacy_state == 'observed':
            conn.execute(
                'INSERT INTO destination_observed_links(client_id,destination,normalized_url,'
                'source,source_board_id,source_job_id,first_observed_at) VALUES(?,?,?,?,?,?,?)',
                (US, legacy.logical_uri, str(job.canonical_url), job.source,
                 job.source_board_id, job.source_job_id, NOW.isoformat()),
            )
        else:
            conn.execute(
                'UPDATE daily_batches SET export_before_sha256=?,export_after_sha256=? WHERE batch_id=?',
                ('a' * 64, 'b' * 64, old.batch_id),
            )
    eu = Sheet('europe')
    batch = prepare(repo, destination(repo, EU, eu), 'eu-after-legacy', [job])
    if legacy_state == 'uncertain':
        assert batch.selected_count == 1
        with pytest.raises(RetryableDestinationConflict, match='overlapping uncertain append'):
            publish(repo, batch, eu)
    else:
        assert batch.selected_count == 0
    assert eu.append_calls == 0
