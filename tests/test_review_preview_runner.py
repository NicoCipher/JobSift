"""Preview-only profile runner, using real receipt persistence and fake workbook."""

import base64
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import test_review_preview_receipt as fixture

from job_scout import profile_delivery_runner as runner
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict, RetryableDestinationConflict
from job_scout.matching.matcher import match_job
from job_scout.review_preview_runner import load_preview_policy, run_review_preview
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore

repo = fixture.repo


@pytest.fixture
def invocation(repo, tmp_path, monkeypatch):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    us = fixture._scope(repo, book, fixture.US)
    policy_file = tmp_path / "explicit-preview.json"
    policy = {
        "version": "review-preview-v1",
        "client_id": fixture.US,
        "verified_destination_id": us[0].destination_id,
        "verified_config_sha256": us[0].config_sha256,
        "preview_destination_id": us[1].destination_id,
        "preview_config_sha256": us[1].config_sha256,
        "allowlist": [list(pair) for pair in fixture.ALLOWLIST],
    }
    policy_file.write_text(json.dumps(policy))
    assert load_preview_policy(policy_file) == us[4]
    for name in ("JOBSIFT_FAN_IN_REPORT", "JOBSIFT_CYPHER_RANKED", "JOBSIFT_STRICT_DELIVERY_BINDING"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JOBSIFT_REVIEW_PREVIEW_MODE", "true")
    monkeypatch.setenv("JOBSIFT_REVIEW_PREVIEW_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("JOBSIFT_PROFILE_CONTROL_ID", us[3].profile_id)
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(b"q"*32).decode().rstrip("="))
    monkeypatch.setattr(runner, "create_repository",
                        lambda path, *, initialized_only: repo if initialized_only else pytest.fail("initialization"))
    gateways = []
    monkeypatch.setattr(runner, "GoogleSheetsGateway", lambda: gateways.append(True) or book)
    monkeypatch.setattr(runner, "run_active_profiles", lambda **kw: pytest.fail("ordinary profile invoked"))
    return book, us, policy_file, policy, gateways


def _action(capsys):
    return json.loads(capsys.readouterr().out)["action"]


def test_explicit_runner_lost_reply_reconciles_and_does_not_resend(invocation, capsys):
    book, us, _, _, gateways = invocation
    book.lose = True
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert book.appends == ["US Needs Review"]
    runner.main()
    assert _action(capsys) == "review_preview_reconciled"
    runner.main()
    assert _action(capsys) == "review_preview_empty"
    assert book.appends == ["US Needs Review"]
    assert len(gateways) == 2
    assert ClientDeliveryProfileStore(us[3].repository).delivered_today(us[2]) == 0


@pytest.mark.parametrize("control,value", [
    ("JOBSIFT_REVIEW_PREVIEW_MODE", "false"),
    ("JOBSIFT_PROFILE_CONTROL_ID", "wrong"),
    ("JOBSIFT_PROVISIONING_KEY", "wrong"),
    ("JOBSIFT_FAN_IN_REPORT", "unexpected"),
    ("JOBSIFT_CYPHER_RANKED", "true"),
])
def test_invalid_or_incompatible_control_never_creates_gateway(invocation, capsys, monkeypatch, control, value):
    book, _, _, _, gateways = invocation
    monkeypatch.setenv(control, value)
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert not gateways and not book.appends


@pytest.mark.parametrize("field,value", [
    ("allowlist", []),
    ("verified_config_sha256", "0"*64),
    ("preview_config_sha256", "0"*64),
    ("preview_destination_id", "wrong"),
])
def test_invalid_policy_never_creates_gateway(invocation, capsys, field, value):
    book, _, path, policy, gateways = invocation
    policy[field] = value
    path.write_text(json.dumps(policy))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert not gateways and not book.appends


def test_ambiguous_unchanged_read_holds_without_another_append(invocation, capsys, monkeypatch):
    book, _, _, _, gateways = invocation
    def rejected_reply(*args):
        raise OSError("uncertain synthetic outcome")
    monkeypatch.setattr(book, "append_table_rows", rejected_reply)
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    monkeypatch.setattr(book, "append_table_rows", lambda *args: pytest.fail("ambiguous retry"))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert len(gateways) == 2 and not book.appends


def test_ordinary_runner_default_does_not_open_preview(monkeypatch, capsys):
    monkeypatch.delenv("JOBSIFT_REVIEW_PREVIEW_MODE", raising=False)
    monkeypatch.delenv("JOBSIFT_REVIEW_PREVIEW_POLICY_FILE", raising=False)
    monkeypatch.delenv("JOBSIFT_FAN_IN_REPORT", raising=False)
    monkeypatch.delenv("JOBSIFT_CYPHER_RANKED", raising=False)
    monkeypatch.setattr(runner, "create_repository", lambda *a, **kw: pytest.fail("unexpected preview"))
    monkeypatch.setattr(runner, "GoogleSheetsGateway", lambda: pytest.fail("unexpected preview gateway"))
    monkeypatch.setattr(runner, "run_active_profiles", lambda **kw: [{"action": "quota_reached"}])
    runner.main()
    assert json.loads(capsys.readouterr().out) == {"profiles": [{"action": "quota_reached"}]}


def test_current_evidence_not_allowed_is_empty_without_gateway(invocation, capsys):
    book, _, path, policy, gateways = invocation
    policy["allowlist"] = [["ashby", ["application_acceptance"]]]
    path.write_text(json.dumps(policy))
    runner.main()
    assert _action(capsys) == "review_preview_empty"
    assert not gateways and not book.appends


def test_paused_parent_never_creates_gateway(invocation, capsys):
    book, us, _, _, gateways = invocation
    with us[3].repository.connect() as c:
        c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert not gateways and not book.appends


def test_duplicate_policy_fields_rejected(invocation, capsys):
    book, _, path, _, gateways = invocation
    path.write_text(path.read_text()[:-1]+',"version":"review-preview-v1"}')
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert not gateways and not book.appends


def test_wrong_valid_key_never_creates_gateway(invocation, capsys, monkeypatch):
    book, _, _, _, gateways = invocation
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(b"z"*32).decode().rstrip("="))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert not gateways and not book.appends


def test_colliding_logical_destinations_isolate_peer_pending_receipts(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    us = fixture._scope(repo, book, fixture.US, destination_prefix="shared")
    eu = fixture._scope(repo, book, fixture.EU, destination_prefix="shared")
    assert us[1].logical_uri == eu[1].logical_uri
    assert us[1].sheet_id != eu[1].sheet_id
    with pytest.raises(BatchConflict, match="worksheet is already registered"):
        ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=fixture.EU, destination_id="physical-conflict", display_name="Fixture",
            spreadsheet="isolated-book", tab_name="US Needs Review",
            column_mapping=fixture.PREVIEW_MAPPING, gateway=book,
            purpose="needs_review", preview_of_destination_id=eu[0].destination_id,
        )

    def run(scope):
        return run_review_preview(
            repository=repo, authorization=scope[4], key=b"q"*32,
            gateway_factory=lambda: book,
        )

    us_pending = fixture._prepare_preview(repo, us)
    # Peer prepared receipt is owned by US. EU skips it without a gateway.
    assert run_review_preview(
        repository=repo, authorization=eu[4], key=b"q"*32,
        gateway_factory=lambda: pytest.fail("peer preview gateway"),
    ) == {"action": "review_preview_empty"}
    book.lose = True
    assert fixture._finish_preview(repo, book, us, us_pending).status == "failed"
    assert book.appends == ["US Needs Review"]
    # EU must not try to reconcile a US journal just because logical IDs match.
    assert run_review_preview(
        repository=repo, authorization=eu[4], key=b"q"*32,
        gateway_factory=lambda: pytest.fail("peer reconciliation gateway"),
    ) == {"action": "review_preview_empty"}

    # Preserve the existing global unresolved-journal constraint. A separate
    # EU candidate holds without a gateway until the owning US journal resolves.
    current = eu[3].read(as_of=datetime.now(UTC))
    post = UUID("01234567-89ab-4cde-8fab-0123456789ac")
    now = datetime.now(UTC)
    second = type(current[0]).model_validate({
        **current[0].model_dump(mode="json"),
        "provider_posting_id": str(post),
        "canonical_url": f"https://jobs.ashbyhq.com/acme/{post}",
        "observed_at": now,
    })
    assert eu[3].stash(
        brief=eu[5], items=[second], withdrawn=[], observed_at=now,
    ) >= 1
    with pytest.raises(RetryableDestinationConflict, match="held by peer"):
        run_review_preview(
            repository=repo, authorization=eu[4], key=b"q"*32,
            gateway_factory=lambda: pytest.fail("peer journal hold gateway"),
        )
    assert run(us) == {"action": "review_preview_reconciled"}
    assert run(eu) == {"action": "review_preview_delivered"}
    assert book.appends == ["US Needs Review", "EU Needs Review"]
    assert len(book.rows["US Needs Review"]) == len(book.rows["EU Needs Review"]) == 2
    assert ClientDeliveryProfileStore(repo).delivered_today(us[2]) == 0
    assert ClientDeliveryProfileStore(repo).delivered_today(eu[2]) == 0


def test_known_pruned_posting_cannot_reappear_as_uncertain_preview(invocation, capsys):
    book, scope, _, _, gateways = invocation
    repo = scope[3].repository
    # Earlier employer-authoritative publication is outside 72 hours.
    # The encrypted Review item separately carries a deceptively fresh hint.
    stale = fixture._normal_posting().model_copy(update={
        "posted_at": datetime.now(UTC) - timedelta(hours=96),
    })
    repo.upsert_job(stale)
    match = match_job(stale, scope[5])
    assert match.decision.value in {"strong_match", "possible_match"}
    repo.save_match(match)
    counts = repo.prune_stale_inventory(retention_hours=72, now=datetime.now(UTC))
    assert counts["deleted_jobs"] == 1
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        row = connection.execute("SELECT source,source_board_id,source_job_id,was_delivered "
                                 "FROM job_identity_ledger").fetchone()
        assert tuple(row) == ("ashby", "acme", str(fixture.POST), 0)
    assert len(scope[3].read(as_of=datetime.now(UTC))) == 1
    runner.main()
    assert _action(capsys) == "review_preview_empty"
    assert not gateways and not book.appends
    assert ClientDeliveryProfileStore(repo).delivered_today(scope[2]) == 0


def test_pruned_stale_hint_blocked_in_both_regions_but_exact_verified_promotion_works(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    us, eu = fixture._scope(repo, book, fixture.US), fixture._scope(repo, book, fixture.EU)
    stale = fixture._normal_posting().model_copy(update={
        "posted_at": datetime.now(UTC) - timedelta(hours=96),
    })
    repo.upsert_job(stale)
    repo.save_scoped_match(match_job(stale, us[5]), "synthetic-scope")
    assert repo.prune_stale_inventory(retention_hours=72, now=datetime.now(UTC))["deleted_jobs"] == 1
    for scope in (us, eu):
        assert run_review_preview(
            repository=repo, authorization=scope[4], key=b"q"*32,
            gateway_factory=lambda: pytest.fail("stale exact identity must hold before Sheet"),
        ) == {"action": "review_preview_empty"}
    # A separately bound genuine publication proof is independent of the
    # uncertain lane. This fixture is a synthetic fresh verified observation,
    # not a claim that the original employer actually republished.
    fresh = fixture._normal_posting()
    batch = fixture._ordinary(repo, us, fresh, "synthetic-exact-new-publication")
    assert batch.selected_count == 1
    from job_scout.orchestration.daily_batch import finalize_daily_batch
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id,
                                sheets_gateway=book).status == "delivered"
    assert book.appends == ["US Jobs"]
    assert ClientDeliveryProfileStore(repo).delivered_today(us[2]) == 1
    assert ClientDeliveryProfileStore(repo).delivered_today(eu[2]) == 0


def test_narrow_review_retention_large_replay(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    us = fixture._scope(repo, book, fixture.US)
    now = datetime.now(UTC)
    jobs, stale_relevant_ids = [], set()
    index = 0

    def make(age, *, related=True, title="Backend Engineer", scoped=False):
        nonlocal index
        index += 1
        token = UUID(int=index)
        base = fixture._normal_posting()
        url = f"https://jobs.ashbyhq.com/acme/{token}"
        job = type(base).model_validate({
            **base.model_dump(),
            "id": f"synthetic-{index}", "source_job_id": str(token), "title": title,
            "job_url": url, "canonical_url": url, "apply_url": url+"/application",
            "description_text": "Build backend services. " * 200,
            "posted_at": None if age is None else now-timedelta(hours=age),
            "discovered_at": now-timedelta(hours=96), "last_seen_at": now-timedelta(hours=96),
            "content_fingerprint": f"synthetic-{index}",
        })
        jobs.append(job)
        repo.upsert_job(job)
        brief = us[5] if related else us[5].model_copy(update={"client_id": "unrelated"})
        result = match_job(job, brief)
        if scoped:
            repo.save_scoped_match(result, "synthetic-scope")
        else:
            repo.save_match(result)
        return job

    for n in range(60):
        job = make(96, scoped=n % 2 == 0)
        stale_relevant_ids.add(job.source_job_id)
    for _ in range(60):
        make(96, title="Payroll Supervisor")
    for _ in range(40):
        make(None)
    for _ in range(40):
        make(96, related=False)
    for _ in range(20):
        make(48)  # Pruned by shorter inventory retention, not outside freshness.
    for _ in range(20):
        make(2)
    with repo.connect() as c:
        before = sum(len(row["payload_json"].encode()) for row in c.execute("SELECT payload_json FROM jobs"))
    counts = repo.prune_stale_inventory(retention_hours=24, now=now)
    assert counts["deleted_jobs"] == 220
    with repo.connect() as c:
        ledger = c.execute("SELECT * FROM job_identity_ledger ORDER BY source_job_id").fetchall()
        assert {row["source_job_id"] for row in ledger} == stale_relevant_ids
        assert all(row["was_delivered"] == 0 for row in ledger)
        ledger_bytes = sum(len(json.dumps(dict(row), separators=(",", ":")).encode()) for row in ledger)
        remaining = sum(len(row["payload_json"].encode()) for row in c.execute("SELECT payload_json FROM jobs"))
    assert len(ledger) == 60
    assert ledger_bytes < before - remaining
    print(json.dumps({"synthetic_jobs": len(jobs), "pruned_jobs": counts["deleted_jobs"],
                      "retained_exact_stale_identities": len(ledger), "ledger_logical_json_bytes": ledger_bytes,
                      "removed_job_payload_json_bytes": before - remaining}, sort_keys=True))


def test_workable_utc_day_is_only_retained_when_entire_day_is_stale(repo):
    """Native UTC-day representation is not a midnight publication promise."""
    from test_workable import DETAIL, ROW, collect

    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    us = fixture._scope(repo, book, fixture.US)
    now = datetime(2026, 12, 24, 12, tzinfo=UTC)
    controls = (
        ("WORKABLE001", "2026-12-21", False),  # midnight is 84h old, day ends only 60h ago
        ("WORKABLE002", "2026-12-20", True),   # entire UTC day outside 72h
    )
    for shortcode, day, _ in controls:
        publication = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(hours=6)
        result, _ = collect(
            rows=[{**ROW, "shortcode": shortcode, "title": "Backend Engineer",
                   "created_at": day, "published_on": day}],
            detail={**DETAIL, "shortcode": shortcode, "title": "Backend Engineer",
                    "published": publication.isoformat()},
            now=publication + timedelta(hours=1),
        )
        job = result.jobs[0]
        assert job.raw_metadata["date_precision"] == "utc_day"
        repo.upsert_job(job)
        match = match_job(job, us[5])
        assert match.decision.value in {"strong_match", "possible_match"}
        repo.save_match(match)

    # Both full payloads remain eligible for ordinary conservative pruning.
    assert repo.prune_stale_inventory(retention_hours=72, now=now)["deleted_jobs"] == 2
    with repo.connect() as c:
        rows = c.execute("SELECT source_job_id FROM job_identity_ledger WHERE source='workable'").fetchall()
    assert {row["source_job_id"] for row in rows} == {shortcode for shortcode, _, retained in controls if retained}


def test_review_stale_retention_requires_consistent_precise_or_entire_day_evidence():
    from job_scout.retention import review_publication_known_stale

    now = datetime(2026, 12, 24, 0, tzinfo=UTC)
    base = fixture._normal_posting()
    # Precisely 96 hours from midnight: all possible instants of the
    # explicitly UTC day are strictly older than the 72-hour cutoff.
    day = datetime(2026, 12, 20, 0, tzinfo=UTC)
    workable = base.model_copy(update={
        "source": "workable", "posted_at": day, "raw_metadata": {"date_precision": "utc_day"},
    })
    assert review_publication_known_stale(job=workable, retention_posted_at=None, now=now)
    assert not review_publication_known_stale(
        job=workable, retention_posted_at=None, now=now-timedelta(seconds=1),
    )
    assert not review_publication_known_stale(
        job=workable, retention_posted_at=day-timedelta(days=1), now=now,
    )
    assert not review_publication_known_stale(
        job=workable.model_copy(update={"raw_metadata": {}}), retention_posted_at=None, now=now,
    )
    # An explicitly precise actual instant need not wait for day end.
    instant = workable.model_copy(update={
        "posted_at": now-timedelta(hours=84), "raw_metadata": {"date_precision": "instant"},
    })
    assert review_publication_known_stale(job=instant, retention_posted_at=None, now=now)
    # Legacy ambiguous midnight uses the latest possible civil-day instant
    # across UTC offsets, unlike the explicitly UTC-corroborated Workable day.
    legacy = base.model_copy(update={"posted_at": day, "raw_metadata": {}})
    assert not review_publication_known_stale(job=legacy, retention_posted_at=None, now=now)
    assert review_publication_known_stale(
        job=legacy, retention_posted_at=None, now=now+timedelta(hours=12),
    )


def _add_second_preview(scope):
    private = scope[3]
    item = private.read(as_of=datetime.now(UTC))[0]
    now = datetime.now(UTC)
    post = UUID("01234567-89ab-4cde-8fab-0123456789ac")
    second = type(item).model_validate({
        **item.model_dump(mode="json"),
        "provider_posting_id": str(post),
        "canonical_url": f"https://jobs.ashbyhq.com/acme/{post}",
        "observed_at": now,
    })
    assert private.stash(brief=scope[5], items=[second], withdrawn=[], observed_at=now) >= 1
    return second


def _prepare_exact(scope, evidence):
    from job_scout.review_preview import prepare_review_preview

    return prepare_review_preview(
        repository=scope[3].repository, private=scope[3], authorization=scope[4],
        provider=evidence.provider, board=evidence.board,
        posting_id=str(evidence.provider_posting_id),
    )


def _assert_held_unpublished(capsys, action, reason):
    assert json.loads(capsys.readouterr().out) == {
        "action": action, "held_unpublished": 1,
        "held_unpublished_reasons": {reason: 1},
    }


def test_changed_policy_unjournaled_receipt_does_not_starve_independent_candidate(invocation, capsys):
    book, scope, path, policy, gateways = invocation
    second = _add_second_preview(scope)
    held = _prepare_exact(scope, second)
    store = DailyBatchStore(scope[3].repository)
    assert store.export_journal(held.batch_id) == (None, None)

    # The explicit new policy still permits both Ashby items. It is NOT
    # authority to change the previously frozen receipt's policy fingerprint.
    policy["allowlist"].append(["gem", ["application_acceptance"]])
    path.write_text(json.dumps(policy))
    runner.main()
    _assert_held_unpublished(capsys, "review_preview_delivered", "policy_changed")
    assert book.appends == ["US Needs Review"] and len(gateways) == 1
    assert book.rows["US Needs Review"][1][2] == fixture.URL
    assert store.get(held.batch_id, preview=True) == held
    assert store.export_journal(held.batch_id) == (None, None)

    with pytest.raises(SystemExit):
        runner.main()
    _assert_held_unpublished(capsys, "review_preview_held", "policy_changed")
    assert book.appends == ["US Needs Review"] and len(gateways) == 1
    with scope[3].repository.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 0


def test_changed_public_row_unjournaled_receipt_does_not_starve_independent_candidate(invocation, capsys):
    book, scope, _, _, gateways = invocation
    second = _add_second_preview(scope)
    held = _prepare_exact(scope, second)
    now = datetime.now(UTC)
    # This is the existing stronger employer observation replacement path,
    # not direct mutation of encrypted evidence or the frozen receipt.
    stronger = type(second).model_validate({
        **second.model_dump(mode="json"),
        "advertised_source": "ashby_public_board_latest_publication",
        "title": "Senior Backend Engineer", "observed_at": now,
    })
    scope[3].stash(brief=scope[5], items=[stronger], withdrawn=[], observed_at=now)
    assert scope[3].read(as_of=datetime.now(UTC))[0].title == "Senior Backend Engineer"
    runner.main()
    _assert_held_unpublished(capsys, "review_preview_delivered", "public_row_changed")
    assert len(gateways) == 1 and book.appends == ["US Needs Review"]
    assert book.rows["US Needs Review"][1][2] == fixture.URL
    store = DailyBatchStore(scope[3].repository)
    assert store.get(held.batch_id, preview=True) == held
    assert store.export_journal(held.batch_id) == (None, None)
    with pytest.raises(SystemExit):
        runner.main()
    _assert_held_unpublished(capsys, "review_preview_held", "public_row_changed")
    assert len(gateways) == 1 and book.appends == ["US Needs Review"]


def test_changed_policy_cannot_skip_pending_journal_or_attempt_peer_candidate(invocation, capsys):
    book, scope, path, policy, gateways = invocation
    second = _add_second_preview(scope)
    held = _prepare_exact(scope, second)
    book.lose = True
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert book.appends == ["US Needs Review"] and len(gateways) == 1
    assert book.rows["US Needs Review"][1][2] == second.canonical_url
    store = DailyBatchStore(scope[3].repository)
    initial_journal = store.export_journal(held.batch_id)
    assert all(initial_journal)
    policy["allowlist"].append(["gem", ["application_acceptance"]])
    path.write_text(json.dumps(policy))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert len(gateways) == 1 and book.appends == ["US Needs Review"]
    assert store.export_journal(held.batch_id) == initial_journal


def test_paused_preview_landed_receipt_releases_verified_peer(invocation, capsys):
    from job_scout.orchestration.daily_batch import finalize_daily_batch

    book, us, _, _, gateways = invocation
    repository = us[3].repository
    eu = fixture._scope(repository, book, fixture.EU)
    book.lose = True
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert book.appends == ["US Needs Review"]
    with repository.connect() as c:
        preview = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256 FROM daily_batches WHERE purpose='needs_review'").fetchone()
        c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
    verified = fixture._ordinary(repository, eu, fixture._normal_posting(), "eu-verified-after-preview")
    assert verified.selected_count == 1
    with pytest.raises(RetryableDestinationConflict, match="uncertain Review preview"):
        finalize_daily_batch(repository=repository, batch_id=verified.batch_id, sheets_gateway=book)
    runner.main()
    assert _action(capsys) == "review_preview_reconciled"
    assert len(gateways) == 2 and book.appends == ["US Needs Review"]
    recovered = DailyBatchStore(repository).get(preview["batch_id"], preview=True)
    assert recovered.status == "delivered" and recovered.generation_id == preview["generation_id"]
    assert DailyBatchStore(repository).export_journal(preview["batch_id"]) == (preview["export_before_sha256"], preview["export_after_sha256"])
    assert finalize_daily_batch(repository=repository, batch_id=verified.batch_id, sheets_gateway=book).status == "delivered"
    assert book.appends == ["US Needs Review", "EU Jobs"]
    profiles = ClientDeliveryProfileStore(repository)
    assert profiles.get(fixture.US, us[0].destination_id).status == "paused"
    assert profiles.delivered_today(us[2]) == 0
    assert profiles.delivered_today(eu[2]) == 1
    assert fixture._ordinary(repository, us, fixture._normal_posting(), "us-duplicate-after-eu").selected_count == 0
    with repository.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert len(gateways) == 2 and book.appends == ["US Needs Review", "EU Jobs"]


@pytest.mark.parametrize("image", ["before", "divergent", "unreadable", "physical_changed"])
def test_paused_preview_absent_or_changed_after_image_never_retries(invocation, capsys, monkeypatch, image):
    book, us, _, _, gateways = invocation
    repository = us[3].repository
    monkeypatch.setattr(book, "append_table_rows", lambda *a: (_ for _ in ()).throw(OSError("synthetic uncertain reply")))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    with repository.connect() as c:
        prior = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
        c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
    if image == "divergent":
        book.rows["US Needs Review"].append(["manual", "fixture", "https://example.invalid/job", "Needs Review"])
    if image == "unreadable":
        monkeypatch.setattr(book, "read_table_rows", lambda *a: (_ for _ in ()).throw(OSError("synthetic read unavailable")))
    elif image == "physical_changed":
        original_metadata = book.sheet_metadata
        monkeypatch.setattr(book, "sheet_metadata", lambda *a: [
            {**tab, "sheet_id": 99} if tab["title"] == "US Needs Review" else tab
            for tab in original_metadata(*a)
        ])
    monkeypatch.setattr(book, "append_table_rows", lambda *a: pytest.fail("paused preview cannot append"))
    for _ in range(2):
        with pytest.raises(SystemExit):
            runner.main()
        assert _action(capsys) == "review_preview_held"
    with repository.connect() as c:
        after = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
    assert tuple(after) == tuple(prior) and not book.appends and len(gateways) == 3
    assert ClientDeliveryProfileStore(repository).delivered_today(us[2]) == 0


@pytest.mark.parametrize("invalid", ["before_missing", "after_missing", "equal", "malformed", "wrong_key", "policy", "config", "snapshot_missing",
                                      "parent_disabled", "preview_disabled", "parent_changed", "wrong_owner", "wrong_plan"])
def test_paused_preview_recovery_scope_mismatch_never_opens_gateway(invocation, capsys, monkeypatch, invalid):
    book, us, path, policy, gateways = invocation
    repository = us[3].repository
    book.lose = True
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    with repository.connect() as c:
        c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
        if invalid == "before_missing":
            c.execute("UPDATE daily_batches SET export_before_sha256=NULL WHERE purpose='needs_review'")
        elif invalid == "after_missing":
            c.execute("UPDATE daily_batches SET export_after_sha256=NULL WHERE purpose='needs_review'")
        elif invalid == "equal":
            c.execute("UPDATE daily_batches SET export_before_sha256=export_after_sha256 WHERE purpose='needs_review'")
        elif invalid == "malformed":
            c.execute("UPDATE daily_batches SET export_before_sha256='not-digest' WHERE purpose='needs_review'")
        elif invalid == "parent_disabled":
            c.execute("UPDATE client_sheet_destinations SET status='disabled' WHERE client_id=? AND destination_id=?", (fixture.US, us[0].destination_id))
        elif invalid == "preview_disabled":
            c.execute("UPDATE client_sheet_destinations SET status='disabled' WHERE client_id=? AND destination_id=?", (fixture.US, us[1].destination_id))
        elif invalid == "parent_changed":
            c.execute("UPDATE client_sheet_destinations SET config_sha256=? WHERE client_id=? AND destination_id=?", ("f"*64, fixture.US, us[0].destination_id))
        elif invalid == "wrong_plan":
            c.execute("UPDATE client_delivery_profiles SET sourcing_plan_id='other-fixture-plan' WHERE client_id=?", (fixture.US,))
        elif invalid == "snapshot_missing":
            c.execute("DELETE FROM source_discovery_cursors WHERE discovery_source='private-deferred-review-v1' AND query_id=?", (us[3].profile_id,))
        prior = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
    if invalid == "wrong_key":
        monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(b"z"*32).decode().rstrip("="))
    elif invalid == "policy":
        policy["allowlist"] = [["ashby", ["application_acceptance"]]]
        path.write_text(json.dumps(policy))
    elif invalid == "config":
        policy["preview_config_sha256"] = "f"*64
        path.write_text(json.dumps(policy))
    elif invalid == "wrong_owner":
        policy["client_id"] = fixture.EU
        path.write_text(json.dumps(policy))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    assert len(gateways) == 1 and book.appends == ["US Needs Review"]
    with repository.connect() as c:
        after = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
    assert tuple(after) == tuple(prior)


@pytest.mark.parametrize("snapshot", ["missing", "valid", "active_missing"])
def test_preview_recovery_active_to_paused_rechecks_key_under_writer_lock(invocation, capsys, monkeypatch, snapshot):
    book, us, _, _, gateways = invocation
    repository = us[3].repository
    book.lose = True
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    with repository.connect() as c:
        if snapshot in {"missing", "active_missing"}:
            c.execute("DELETE FROM source_discovery_cursors WHERE discovery_source='private-deferred-review-v1' AND query_id=?", (us[3].profile_id,))
        prior = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
    original_finalize = DailyBatchStore.finalize
    def pause_at_lock(store, *args, **kwargs):
        if snapshot != "active_missing":
            with repository.connect() as c:
                c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
        return original_finalize(store, *args, **kwargs)
    monkeypatch.setattr(DailyBatchStore, "finalize", pause_at_lock)
    reads = []
    original_read = book.read_table_rows
    monkeypatch.setattr(book, "read_table_rows", lambda *a: reads.append(True) or original_read(*a))
    monkeypatch.setattr(book, "append_table_rows", lambda *a: pytest.fail("reconciliation must not append"))
    if snapshot == "missing":
        with pytest.raises(SystemExit):
            runner.main()
        assert _action(capsys) == "review_preview_held"
        assert not reads
    else:
        runner.main()
        assert _action(capsys) == "review_preview_reconciled"
        assert reads
    with repository.connect() as c:
        after = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status FROM daily_batches WHERE purpose='needs_review'").fetchone()
    assert tuple(after)[:-1] == tuple(prior)[:-1]
    assert after["status"] == ("failed" if snapshot == "missing" else "delivered")
    assert len(gateways) == 2 and book.appends == ["US Needs Review"]


def test_paused_prepared_preview_unreadable_preserves_receipt(invocation, capsys, monkeypatch):
    book, us, _, _, gateways = invocation
    repository = us[3].repository
    # Process death at the append boundary leaves an already committed
    # prepared journal. No simulated Sheet row was written.
    def stop_process(*_args):
        raise SystemExit(73)
    monkeypatch.setattr(book, "append_table_rows", stop_process)
    with pytest.raises(SystemExit) as crash:
        runner.main()
    assert crash.value.code == 73
    assert capsys.readouterr().out == ""
    with repository.connect() as c:
        prior = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status,error FROM daily_batches WHERE purpose='needs_review'").fetchone()
        assert prior["status"] == "prepared" and all(prior[name] for name in ("export_before_sha256", "export_after_sha256"))
        c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=?", (fixture.US,))
    def unavailable(*_args):
        raise OSError("synthetic worksheet read unavailable")
    monkeypatch.setattr(book, "read_table_rows", unavailable)
    monkeypatch.setattr(book, "append_table_rows", lambda *a: pytest.fail("paused recovery cannot append"))
    with pytest.raises(SystemExit):
        runner.main()
    assert _action(capsys) == "review_preview_held"
    with repository.connect() as c:
        after = c.execute("SELECT batch_id,generation_id,export_before_sha256,export_after_sha256,status,error FROM daily_batches WHERE purpose='needs_review'").fetchone()
    assert tuple(after) == tuple(prior)
    assert len(gateways) == 2 and not book.appends
