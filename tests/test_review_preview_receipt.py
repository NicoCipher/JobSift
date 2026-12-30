"""Disposable exact entrypoint replay of the separate Review receipt."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import test_job34_paired_delivery as paired
from test_job34_paired_delivery import EU, US

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import (
    BatchConflict,
    DailyBatchRequest,
    RetryableDestinationConflict,
)
from job_scout.domain.models import Job, SearchBrief
from job_scout.domain.review_preview import REVIEW_DISPOSITION
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.review_evidence import ReviewEvidence, _stable_brief_fingerprint
from job_scout.review_preview import (
    ReviewPreviewAuthorization,
    finalize_review_preview,
    prepare_review_preview,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore

repo = paired.repo

POST = UUID("01234567-89ab-4cde-8fab-0123456789ab")
URL = f"https://jobs.ashbyhq.com/acme/{POST}"
MAPPING = {"Job Title": "Role", "Company Name": "Company", "Job Link": "URL"}
PREVIEW_MAPPING = MAPPING | {"Review Disposition": "Disposition"}
ALLOWLIST = (("ashby", ("application_acceptance", "original_publication")),)


class Workbook:
    """One workbook, four existing distinct synthetic tabs."""
    def __init__(self):
        self.rows = {
            "US Jobs": [["Role", "Company", "URL"]],
            "EU Jobs": [["Role", "Company", "URL"]],
            "US Needs Review": [["Role", "Company", "URL", "Disposition"]],
            "EU Needs Review": [["Role", "Company", "URL", "Disposition"]],
        }
        self.appends = []
        self.lose = False

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "isolated-book"
        return [{"sheet_id": i, "title": tab} for i, tab in enumerate(self.rows, 1)]

    def read_rows(self, spreadsheet_id, tab):
        assert spreadsheet_id == "isolated-book"
        return [row.copy() for row in self.rows[tab]]

    read_table_rows = read_rows

    def append_table_rows(self, spreadsheet_id, tab, rows):
        assert spreadsheet_id == "isolated-book"
        self.appends.append(tab)
        self.rows[tab].extend(row.copy() for row in rows)
        if self.lose:
            self.lose = False
            raise OSError("synthetic lost reply after commit")


def _scope(repo, book, client_id, *, destination_prefix=None):
    region, prefix, country = ("us", "US", "US") if client_id == US else ("eu", "EU", "PL")
    store = ClientSheetDestinationStore(repo)
    destination_prefix = destination_prefix or region
    parent = store.register_google_sheet(
        client_id=client_id, destination_id=f"{destination_prefix}-verified", display_name="Fixture",
        spreadsheet="isolated-book", tab_name=f"{prefix} Jobs", column_mapping=MAPPING, gateway=book,
    )
    preview = store.register_google_sheet(
        client_id=client_id, destination_id=f"{destination_prefix}-review", display_name="Fixture",
        spreadsheet="isolated-book", tab_name=f"{prefix} Needs Review",
        column_mapping=PREVIEW_MAPPING, gateway=book, purpose="needs_review",
        preview_of_destination_id=parent.destination_id,
    )
    plan_id = f"fixture-plan-{region}"
    brief = SearchBrief.model_validate({
        "client_id": client_id, "target_roles": ["Backend Engineer"],
        "target_market": {
            "countries": ["United States" if region == "us" else "Poland"],
            "intent": "must", "unknown_policy": "reject",
        },
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
    })
    profile = ClientDeliveryProfileStore(repo).upsert(
        client_id=client_id, destination_id=parent.destination_id, sourcing_plan_id=plan_id,
        daily_quota=10, timezone="Africa/Lagos", status="active", delivery_mode="review",
    )
    OperatorClientStore(repo).upsert(
        client_id=client_id, display_name="Fixture", destination_id=parent.destination_id,
        destination_name="Fixture", sourcing_plan_id=plan_id, brief=brief,
    )
    private = DeferredReviewStore(
        repo, profile_id=delivery_profile_control_id(client_id, parent.destination_id), key=b"q"*32,
    )
    now = datetime.now(UTC)
    evidence = ReviewEvidence(
        board="acme", provider_posting_id=POST, canonical_url=URL,
        title="Backend Engineer", employer="Acme", client_id=client_id, region=region,
        brief_sha256=_stable_brief_fingerprint(brief), countries_matching_scope=(country,),
        observed_at=now, advertised_at=now-timedelta(hours=1), expires_at=now+timedelta(hours=2),
    )
    assert private.stash(brief=brief, items=[evidence], withdrawn=[], observed_at=now) == 1
    auth = ReviewPreviewAuthorization(
        client_id, parent.destination_id, parent.config_sha256,
        preview.destination_id, preview.config_sha256, ALLOWLIST,
    )
    return parent, preview, profile, private, auth, brief


def _prepare_preview(repo, scope):
    return prepare_review_preview(
        repository=repo, private=scope[3], authorization=scope[4],
        provider="ashby", board="acme", posting_id=str(POST),
    )


def _finish_preview(repo, book, scope, result, **kwargs):
    return finalize_review_preview(
        repository=repo, private=scope[3], authorization=scope[4],
        batch_id=result.batch_id, expected_generation_id=result.generation_id,
        sheets_gateway=book, **kwargs,
    )


def _ordinary(repo, scope, posting, idempotency_key):
    parent, *_, brief = scope
    repo.upsert_job(posting)
    repo.save_match(match_job(posting, brief))
    now = datetime.now(UTC)
    proof = OriginalPublicationProof(
        job_id=posting.id, source=posting.source, board=posting.source_board_id,
        provider_posting_id=posting.source_job_id, canonical_url=str(posting.canonical_url),
        content_fingerprint=posting.content_fingerprint,
        authority="employer_verified_first_publication", evidence_ref="synthetic-exact-proof",
        original_at=posting.posted_at, verified_at=now,
    )
    request = DailyBatchRequest(
        client_id=parent.client_id, destination=parent.logical_uri,
        destination_id=parent.destination_id, destination_config_sha256=parent.config_sha256,
        idempotency_key=idempotency_key, requested_quota=1,
        evidence_scope_id="synthetic", evaluation_id="synthetic", candidate_job_ids=(posting.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(parent.client_id, (posting.id,)),
        max_posting_age_hours=72, freshness_evaluated_at=now, unknown_posting_age_policy="reject",
        original_publication_proofs=(proof,),
    )
    return prepare_daily_batch(repository=repo, request=request)


def _normal_posting():
    now = datetime.now(UTC)
    return Job(
        id="real-test-posting", source="ashby", source_job_id=str(POST), source_board_id="acme",
        title="Backend Engineer", company="Acme", employer_id="acme",
        job_url=URL, canonical_url=URL, apply_url=URL+"/application",
        description_text="Develop backend software in a fully remote role.",
        eligible_countries={"United States", "Poland"}, remote_status="remote",
        posted_at=now-timedelta(hours=1), discovered_at=now, last_seen_at=now,
        content_fingerprint="verified-synthetic",
    )


def test_preview_lost_reply_reconciles_then_verified_promotion_preserves_quota_and_peer_dedupe(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    us, eu = _scope(repo, book, US), _scope(repo, book, EU)
    preview = _prepare_preview(repo, us)
    with pytest.raises(BatchConflict, match="ordinary delivery"):
        finalize_daily_batch(repository=repo, batch_id=preview.batch_id, sheets_gateway=book)
    with pytest.raises(RetryableDestinationConflict, match="another region"):
        _prepare_preview(repo, eu)
    book.lose = True
    lost = _finish_preview(repo, book, us, preview)
    assert lost.status == "failed"
    assert book.appends == ["US Needs Review"]
    assert book.rows["US Needs Review"][1] == ["Backend Engineer", "Acme", URL, REVIEW_DISPOSITION]
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batch_items", "exports", "group_deliveries",
                      "destination_observed_links"):
            assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        row = c.execute("SELECT request_json FROM daily_batches WHERE batch_id=?",
                        (preview.batch_id,)).fetchone()
        assert "missing_proof" not in row[0] and "observed_at" not in row[0]
    profiles = ClientDeliveryProfileStore(repo)
    assert profiles.delivered_today(us[2]) == 0
    posting = _normal_posting()
    verified_us = _ordinary(repo, us, posting, "ordinary-us")
    verified_eu = _ordinary(repo, eu, posting, "ordinary-eu")
    assert verified_us.selected_count == verified_eu.selected_count == 1
    with pytest.raises(RetryableDestinationConflict, match="uncertain Review preview"):
        finalize_daily_batch(repository=repo, batch_id=verified_us.batch_id, sheets_gateway=book)
    confirmed = _finish_preview(repo, book, us, preview, reconcile_only=True)
    assert confirmed.status == "delivered"
    assert _finish_preview(repo, book, us, preview).status == "delivered"
    assert profiles.delivered_today(us[2]) == 0
    delivered = finalize_daily_batch(repository=repo, batch_id=verified_us.batch_id, sheets_gateway=book)
    assert delivered.status == "delivered"
    blocked = finalize_daily_batch(repository=repo, batch_id=verified_eu.batch_id, sheets_gateway=book)
    assert blocked.status == "failed"
    assert book.appends == ["US Needs Review", "US Jobs"]
    assert profiles.delivered_today(us[2]) == 1
    assert profiles.delivered_today(eu[2]) == 0
    assert _ordinary(repo, eu, posting, "ordinary-eu-repeat").selected_count == 0
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


def test_default_deny_and_ordinary_scope_guards(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    scope = _scope(repo, book, US)
    parent, preview, profile, private, auth, _brief = scope
    with pytest.raises(RetryableDestinationConflict, match="not explicitly authorized"):
        _prepare_preview(repo, (parent, preview, profile, private, replace(auth, allowlist=()), _brief))
    store = ClientSheetDestinationStore(repo)
    assert store.list(US) == (parent,)
    with pytest.raises(BatchConflict, match="purpose"):
        store.get(US, preview.destination_id)
    with pytest.raises(BatchConflict, match="requires a verified destination"):
        ClientDeliveryProfileStore(repo).upsert(
            client_id=US, destination_id=preview.destination_id, sourcing_plan_id="fixture",
            daily_quota=10, status="active", delivery_mode="auto", timezone="Africa/Lagos",
        )
    with pytest.raises(BatchConflict, match="purpose is immutable"):
        store.register_google_sheet(
            client_id=US, destination_id=preview.destination_id, display_name="Fixture",
            spreadsheet="isolated-book", tab_name="US Needs Review", column_mapping=MAPPING,
            gateway=book,
        )
    assert book.appends == []


def test_visible_duplicate_and_history_import_are_held(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    us = _scope(repo, book, US)
    receipt = _prepare_preview(repo, us)
    # Existing unjournaled application variant is not an invented receipt.
    book.rows["US Needs Review"].append(
        ["Already visible", "Acme", URL + "/application?utm_source=x", "manual"]
    )
    with pytest.raises(RetryableDestinationConflict, match="already visible"):
        _finish_preview(repo, book, us, receipt)
    assert book.appends == []
    assert DailyBatchStore(repo).export_journal(receipt.batch_id) == (None, None)
    with pytest.raises(BatchConflict, match="verified delivery/history"):
        repo.observe_destination_links(client_id=US, destination=us[1].logical_uri, links=[URL])
    with pytest.raises(BatchConflict, match="verified delivery/history"):
        repo.observe_destination_links(
            client_id=EU, destination="gsheet://isolated-book/US%20Needs%20Review", links=[URL],
        )
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM destination_observed_links").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


def test_exact_purpose_schema_receipt_and_numeric_tab_identity_are_pinned(repo, monkeypatch):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    us = _scope(repo, book, US)
    parent, preview, profile, private, auth, brief = us
    with pytest.raises(BatchConflict, match="separate labeled tab"):
        ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=US, destination_id="invalid-review", display_name="Fixture",
            spreadsheet="isolated-book", tab_name="US Needs Review",
            column_mapping=MAPPING | {"Status": "Disposition"}, gateway=book,
            purpose="needs_review", preview_of_destination_id=parent.destination_id,
        )
    scope = (parent, preview, profile, private, replace(
        auth, allowlist=(("ashby", ("original_publication",)),)), brief)
    with pytest.raises(RetryableDestinationConflict, match="not currently eligible"):
        _prepare_preview(repo, scope)
    scope = (parent, preview, profile, private, replace(auth, preview_config_sha256="0"*64), brief)
    with pytest.raises(RetryableDestinationConflict, match="binding changed"):
        _prepare_preview(repo, scope)
    receipt = _prepare_preview(repo, us)
    original_metadata = book.sheet_metadata
    monkeypatch.setattr(book, "sheet_metadata", lambda spreadsheet: [
        dict(item, sheet_id=item["sheet_id"] + 100)
        if item["title"] == "US Needs Review" else item
        for item in original_metadata(spreadsheet)
    ])
    with pytest.raises(RetryableDestinationConflict, match="tab no longer exists"):
        _finish_preview(repo, book, us, receipt)
    assert book.appends == []
    assert DailyBatchStore(repo).export_journal(receipt.batch_id) == (None, None)


def test_expired_observation_and_receipt_drift_fail_closed(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    us = _scope(repo, book, US)
    receipt = _prepare_preview(repo, us)
    # Corrupting frozen public fields cannot retain the original generation.
    import json
    with repo.connect() as c:
        raw = c.execute("SELECT request_json FROM daily_batches WHERE batch_id=?",
                        (receipt.batch_id,)).fetchone()[0]
        altered = json.loads(raw)
        altered["row"]["title"] = "different public row"
        c.execute("UPDATE daily_batches SET request_json=? WHERE batch_id=?",
                  (json.dumps(altered), receipt.batch_id))
    with pytest.raises(BatchConflict, match="receipt identity changed"):
        _finish_preview(repo, book, us, receipt)
    with repo.connect() as c:
        c.execute("UPDATE daily_batches SET request_json=? WHERE batch_id=?", (raw, receipt.batch_id))
    us[3].prune(as_of=datetime.now(UTC)+timedelta(hours=3))
    with pytest.raises(RetryableDestinationConflict, match="not currently eligible"):
        _finish_preview(repo, book, us, receipt)
    assert book.appends == []
    assert DailyBatchStore(repo).export_journal(receipt.batch_id) == (None, None)


def test_disposition_is_digest_covered_and_never_retried_after_lost_reply(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    us = _scope(repo, book, US)
    receipt = _prepare_preview(repo, us)
    book.lose = True
    assert _finish_preview(repo, book, us, receipt).status == "failed"
    book.rows["US Needs Review"][1][3] = "Verified"
    with pytest.raises(RetryableDestinationConflict, match="not confirmed"):
        _finish_preview(repo, book, us, receipt, reconcile_only=True)
    assert book.appends == ["US Needs Review"]
    book.rows["US Needs Review"][1][3] = REVIEW_DISPOSITION
    assert _finish_preview(repo, book, us, receipt, reconcile_only=True).status == "delivered"
    assert book.appends == ["US Needs Review"]


def test_legacy_schema_remains_verified_without_automatic_preview_install(tmp_path):
    from job_scout.delivery_destinations import DESTINATION_SCHEMA
    from job_scout.storage.daily_batches import BATCH_SCHEMA
    from job_scout.storage.sqlite import SQLiteRepository

    legacy = SQLiteRepository(tmp_path / "legacy.db")
    ds = DESTINATION_SCHEMA.split("  purpose TEXT", 1)
    ds = ds[0] + "  PRIMARY KEY(client_id, destination_id)" + ds[1].split(
        "  PRIMARY KEY(client_id, destination_id)", 1
    )[1]
    bs = BATCH_SCHEMA.split("  purpose TEXT", 1)
    bs = bs[0] + "  UNIQUE(client_id, destination, idempotency_key)" + bs[1].split(
        "  UNIQUE(client_id, destination, idempotency_key)", 1
    )[1]
    with legacy.connect() as c:
        c.executescript(ds)
        c.executescript(bs)
    book = Workbook()
    store = ClientSheetDestinationStore(legacy)
    parent = store.register_google_sheet(
        client_id=US, destination_id="legacy-parent", display_name="Fixture",
        spreadsheet="isolated-book", tab_name="US Jobs", column_mapping=MAPPING, gateway=book,
    )
    assert parent.purpose == "verified"
    assert "purpose" not in parent.model_dump()
    assert store.get(US, parent.destination_id) == parent
    with pytest.raises(BatchConflict, match="schema is not installed"):
        store.register_google_sheet(
            client_id=US, destination_id="new-review", display_name="Fixture",
            spreadsheet="isolated-book", tab_name="US Needs Review", column_mapping=PREVIEW_MAPPING,
            gateway=book, purpose="needs_review", preview_of_destination_id=parent.destination_id,
        )
    brief = SearchBrief.model_validate({
        "client_id": US, "target_roles": ["Backend Engineer"],
        "target_market": {"countries": ["United States"], "intent": "must", "unknown_policy": "reject"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
    })
    verified = _ordinary(legacy, (parent, brief), _normal_posting(), "legacy")
    assert finalize_daily_batch(repository=legacy, batch_id=verified.batch_id,
                                sheets_gateway=book).status == "delivered"
    with legacy.connect() as c:
        assert "purpose" not in {r["name"] for r in c.execute("PRAGMA table_info(daily_batches)")}
        assert "purpose" not in {r["name"] for r in c.execute("PRAGMA table_info(client_sheet_destinations)")}
    assert book.appends == ["US Jobs"]


def test_preview_label_or_tab_excluded_from_offline_verified_history_import(tmp_path):
    import csv

    from job_scout.history import historical_records
    from job_scout.target_universe import read_historical_links

    path = tmp_path / "mixed-operator-export.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["sheet", "url", "status", "Disposition"])
        writer.writeheader()
        writer.writerows([
            {"sheet": "US Needs Review", "url": URL, "status": ""},
            {"sheet": "Renamed", "url": URL, "Disposition": REVIEW_DISPOSITION},
            {"sheet": "US Jobs", "url": URL, "status": "Applied"},
        ])
    # Source-target exploration is unchanged; verified-history import is fail-closed.
    assert len(read_historical_links(path)) == 3
    records = historical_records(path)
    assert len(records) == 1
    assert records[0].source_sheet == "US Jobs"


def test_unregistered_legacy_tab_name_cannot_import_preview_workbook(repo):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = Workbook()
    _scope(repo, book, US)
    with pytest.raises(BatchConflict, match="Review preview"):
        repo.observe_destination_links(
            client_id=US, destination="gsheet://isolated-book/renamed-tab", links=[URL],
        )
