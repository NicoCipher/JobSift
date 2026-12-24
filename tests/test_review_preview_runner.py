"""Preview-only profile runner, using real receipt persistence and fake workbook."""

import base64
import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
import test_review_preview_receipt as fixture

from job_scout import profile_delivery_runner as runner
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict, RetryableDestinationConflict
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
