"""Use real scoped producer and idle recovery with synthetic employer/Sheet fixtures."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import test_review_preview_receipt as paired
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_mixed_publication_preparation import discover, mixed_setup
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout import pending_auto_proofs
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import DailyBatchRequest, RetryableDestinationConflict
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import AshbyPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore


def _auto(profiles, profile):
    profiles.upsert(
        client_id=profile.client_id, destination_id=profile.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id, daily_quota=profile.daily_quota,
        timezone=profile.timezone, status="active", delivery_mode="auto",
    )


def _transition(repo, client_id, transition):  # noqa: F811
    with repo.connect() as connection:
        if transition == "pause":
            connection.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (client_id,))
        else:
            connection.execute("UPDATE client_delivery_profiles SET delivery_mode='review' WHERE client_id=?", (client_id,))


def _prepared(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    profiles = ClientDeliveryProfileStore(repo)
    _auto(profiles, profiles.get(brief.client_id, dest.destination_id))
    grant = replace(grant, config=replace(grant.config, prepare_for_auto_profile=True))
    discover(repo, monkeypatch, tmp_path, brief, grant, scenario="gem_only")
    store = DailyBatchStore(repo)
    batch = store.recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch is not None and batch.selected_count == 1
    return brief, sheet, dest, store, batch


def _recover(repo, sheet):  # noqa: F811
    return pending_auto_proofs.consume_pending_auto_proofs(repo, gateway_factory=lambda: sheet)


@pytest.mark.parametrize("transition", ["pause", "review"])
def test_landed_auto_receipt_recovers_after_profile_transition(repo, monkeypatch, tmp_path, transition):  # noqa: F811
    brief, sheet, _, store, batch = _prepared(repo, monkeypatch, tmp_path)
    sheet.uncertain = True
    assert _recover(repo, sheet)["held_receipts"] == 1
    assert sheet.append_calls == 1
    journal = store.export_journal(batch.batch_id)
    assert all(journal)
    _transition(repo, brief.client_id, transition)
    assert pending_auto_proofs.has_pending_auto_proofs(repo)
    monkeypatch.setattr(sheet, "append_table_rows", lambda *a: pytest.fail("no new send after transition"))
    recovered = _recover(repo, sheet)
    assert recovered["delivered_receipts"] == 1
    actual = store.get(batch.batch_id)
    assert actual.status == "delivered" and actual.generation_id == batch.generation_id
    assert actual.request == batch.request and actual.items == batch.items
    assert store.export_journal(batch.batch_id) == journal
    assert sheet.append_calls == 1
    assert pending_auto_proofs.consume_pending_auto_proofs(
        repo, gateway_factory=lambda: pytest.fail("no second recovery gateway"),
    )["considered"] == 0


@pytest.mark.parametrize("transition", ["pause", "review"])
@pytest.mark.parametrize("image", ["before", "divergent"])
def test_absent_after_image_remains_held_without_resend(repo, monkeypatch, tmp_path, transition, image):  # noqa: F811
    brief, sheet, _, store, batch = _prepared(repo, monkeypatch, tmp_path)

    def lost_before(*args):
        raise OSError("synthetic uncertain response; after-image absent")

    monkeypatch.setattr(sheet, "append_table_rows", lost_before)
    assert _recover(repo, sheet)["held_receipts"] == 1
    journal = store.export_journal(batch.batch_id)
    assert all(journal)
    _transition(repo, brief.client_id, transition)
    if image == "divergent":
        sheet.values.append(["manual synthetic row", "", "", "", ""])
    monkeypatch.setattr(sheet, "append_table_rows", lambda *a: pytest.fail("no retry after profile transition"))
    assert _recover(repo, sheet)["held_receipts"] == 1
    assert store.get(batch.batch_id).status == "failed"
    assert store.export_journal(batch.batch_id) == journal
    assert len(sheet.values) == (2 if image == "divergent" else 1)
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 0


@pytest.mark.parametrize("transition", ["pause", "review"])
def test_unjournaled_prepared_receipt_excluded_after_transition(repo, monkeypatch, tmp_path, transition):  # noqa: F811
    brief, _, _, store, batch = _prepared(repo, monkeypatch, tmp_path)
    _transition(repo, brief.client_id, transition)
    assert not pending_auto_proofs.has_pending_auto_proofs(repo)
    assert pending_auto_proofs.consume_pending_auto_proofs(
        repo, gateway_factory=lambda: pytest.fail("unjournaled transitioned receipt"),
    )["considered"] == 0
    assert store.get(batch.batch_id) == batch
    assert store.export_journal(batch.batch_id) == (None, None)


@pytest.mark.parametrize("malformed", ["hash", "equal", "config", "missing_before"])
def test_malformed_journal_or_changed_destination_never_creates_gateway(repo, monkeypatch, tmp_path, malformed):  # noqa: F811
    brief, sheet, dest, store, batch = _prepared(repo, monkeypatch, tmp_path)
    sheet.uncertain = True
    assert _recover(repo, sheet)["held_receipts"] == 1
    _transition(repo, brief.client_id, "pause")
    with repo.connect() as c:
        if malformed == "hash":
            c.execute("UPDATE daily_batches SET export_before_sha256='not-a-hash' WHERE batch_id=?", (batch.batch_id,))
        elif malformed == "equal":
            c.execute("UPDATE daily_batches SET export_before_sha256=export_after_sha256 WHERE batch_id=?", (batch.batch_id,))
        elif malformed == "missing_before":
            c.execute("UPDATE daily_batches SET export_before_sha256=NULL WHERE batch_id=?", (batch.batch_id,))
        else:
            c.execute("UPDATE client_sheet_destinations SET config_sha256=? WHERE client_id=? AND destination_id=?",
                      ("0"*64, brief.client_id, dest.destination_id))
    journal = store.export_journal(batch.batch_id)
    outcome = pending_auto_proofs.consume_pending_auto_proofs(
        repo, gateway_factory=lambda: pytest.fail("invalid confirmed-only scope"),
    )
    # The incomplete pair is not selected for automated recovery at all.
    assert outcome["held_receipts"] == int(malformed != "missing_before")
    assert store.export_journal(batch.batch_id) == journal
    assert store.get(batch.batch_id).status == "failed"
    assert sheet.append_calls == 1


def _paired_batch(repo, scope, job, *, automatic):  # noqa: F811
    parent, _, _, _, _, brief = scope
    managed = OperatorClientStore(repo).get(brief.client_id)
    assert managed is not None
    repo.upsert_job(job)
    repo.save_match(match_job(job, brief))
    proof = AshbyPublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        published_at=job.posted_at, verified_at=NOW,
        application_url=str(job.apply_url), observed_form_url=str(job.apply_url), form_sha256="a"*64,
    )
    assert proof.matches(job)
    request = DailyBatchRequest(
        client_id=brief.client_id, destination=parent.logical_uri,
        destination_id=parent.destination_id, destination_config_sha256=parent.config_sha256,
        idempotency_key="paired-auto-recovery", requested_quota=1,
        evidence_scope_id=managed.sourcing_plan_id + ":synthetic", evaluation_id="synthetic",
        brief_revision_id=f"operator-r{managed.brief_revision}", brief_sha256=managed.brief_sha256,
        candidate_job_ids=(job.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(brief.client_id, (job.id,)),
        max_posting_age_hours=72, freshness_evaluated_at=NOW, unknown_posting_age_policy="reject",
        ashby_publication_proofs=(proof,), managed_proof_delivery_mode="auto" if automatic else None,
    )
    return prepare_daily_batch(repository=repo, request=request)


def test_paired_peer_held_then_suppressed_after_paused_owner_recovery(repo, monkeypatch):  # noqa: F811
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = paired.Workbook()
    us, eu = paired._scope(repo, book, paired.US), paired._scope(repo, book, paired.EU)
    scopes = []
    for scope in (us, eu):
        revised = scope[5].model_copy(update={"preferred_terms": ["backend"]})
        config = OperatorClientStore(repo).get(revised.client_id)
        assert config is not None
        OperatorClientStore(repo).upsert(
            client_id=config.client_id, display_name=config.display_name,
            destination_id=config.destination_id, destination_name=config.destination_name,
            sourcing_plan_id=config.sourcing_plan_id, brief=revised,
        )
        scopes.append((*scope[:5], revised))
    us, eu = scopes
    _auto(ClientDeliveryProfileStore(repo), us[2])
    posted = NOW - timedelta(hours=1)
    job = paired._normal_posting().model_copy(update={
        "posted_at": posted, "discovered_at": NOW, "last_seen_at": NOW,
        "raw_metadata": {"publishedAt": posted.isoformat(), "isListed": True, "employer_publication_required": True},
    })
    first = _paired_batch(repo, us, job, automatic=True)
    peer = _paired_batch(repo, eu, job, automatic=False)
    assert first.selected_count == peer.selected_count == 1
    book.lose = True
    assert _recover(repo, book)["held_receipts"] == 1
    _transition(repo, paired.US, "pause")
    with pytest.raises(RetryableDestinationConflict, match="overlapping uncertain append"):
        finalize_daily_batch(repository=repo, batch_id=peer.batch_id, sheets_gateway=book)
    monkeypatch.setattr(book, "append_table_rows", lambda *a: pytest.fail("no further append"))
    assert _recover(repo, book)["delivered_receipts"] == 1
    assert finalize_daily_batch(repository=repo, batch_id=peer.batch_id, sheets_gateway=book).status == "failed"
    assert book.appends == ["US Jobs"]
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


def _freeze(monkeypatch):
    from job_scout import delivery_profiles, live_runner
    from job_scout.storage import daily_batches, sqlite

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    for module in (daily_batches, sqlite, live_runner, delivery_profiles):
        monkeypatch.setattr(module, "datetime", Clock)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres", reason="native disposable PostgreSQL CI only")
@pytest.mark.parametrize("transition", ["pause", "review"])
def test_native_landed_auto_receipt_recovers_after_transition(migration_database, monkeypatch, tmp_path, transition):  # noqa: F811
    import test_mixed_publication_preparation as fixture

    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    monkeypatch.setattr(fixture.source_discovery, "create_repository", lambda _: native)
    _freeze(monkeypatch)
    test_landed_auto_receipt_recovers_after_profile_transition(native, monkeypatch, tmp_path, transition)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres", reason="native disposable PostgreSQL CI only")
def test_native_paired_peer_after_paused_owner_recovery(migration_database, monkeypatch):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    _freeze(monkeypatch)
    test_paired_peer_held_then_suppressed_after_paused_owner_recovery(native, monkeypatch)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres", reason="native disposable PostgreSQL CI only")
@pytest.mark.parametrize("scenario", ["before", "divergent", "config", "hash"])
def test_native_no_send_after_transition(migration_database, monkeypatch, tmp_path, scenario):  # noqa: F811
    import test_mixed_publication_preparation as fixture

    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    monkeypatch.setattr(fixture.source_discovery, "create_repository", lambda _: native)
    _freeze(monkeypatch)
    if scenario in {"before", "divergent"}:
        test_absent_after_image_remains_held_without_resend(native, monkeypatch, tmp_path, "pause", scenario)
    else:
        test_malformed_journal_or_changed_destination_never_creates_gateway(native, monkeypatch, tmp_path, scenario)
