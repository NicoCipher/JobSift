"""Exact official application-route duplicates in the distinct Review ledger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import test_review_preview_receipt as fixture

from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.domain.review_preview import REVIEW_DISPOSITION
from job_scout.review_evidence import (
    PinpointReviewEvidence,
    TeamtailorReviewEvidence,
    _stable_brief_fingerprint,
)
from job_scout.review_preview import prepare_review_preview
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore

repo = fixture.repo
PINPOINT = UUID("01234567-89ab-4cde-8fab-0123456789ac")


def _provider_scope(repo, book, provider):
    scope = fixture._scope(repo, book, fixture.US)
    parent, preview, profile, private, auth, brief = scope
    now = datetime.now(UTC)
    cls, posting, url = (
        (PinpointReviewEvidence, PINPOINT, f"https://acme.pinpointhq.com/en/postings/{PINPOINT}")
        if provider == "pinpoint"
        else (
            TeamtailorReviewEvidence,
            "123456",
            "https://acme.teamtailor.com/jobs/123456-backend-engineer",
        )
    )
    evidence = cls(
        board="acme",
        provider_posting_id=posting,
        canonical_url=url,
        title="Backend Engineer",
        employer="Acme",
        client_id=fixture.US,
        region="us",
        brief_sha256=_stable_brief_fingerprint(brief),
        countries_matching_scope=("US",),
        observed_at=now,
        advertised_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=2),
    )
    assert private.stash(brief=brief, items=[evidence], withdrawn=[], observed_at=now) >= 1
    auth = replace(
        auth, allowlist=((provider, ("application_acceptance", "original_publication")),)
    )
    result = prepare_review_preview(
        repository=repo,
        private=private,
        authorization=auth,
        provider=provider,
        board="acme",
        posting_id=str(posting),
    )
    return (parent, preview, profile, private, auth, brief), result, url


@pytest.mark.parametrize("provider", ("pinpoint", "teamtailor"))
@pytest.mark.parametrize(
    "existing",
    (
        "same_application",
        "same_application_tracking",
        "same_history_alias",
        "other_tenant",
        "other_posting",
        "wrong_path",
    ),
)
def test_exact_application_link_in_registered_review_tab(repo, provider, existing):
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    book = fixture.Workbook()
    scope, receipt, url = _provider_scope(repo, book, provider)
    existing_url = url + "/applications/new"
    if existing == "same_application_tracking":
        existing_url += "?utm_source=fixture"
    elif existing == "same_history_alias":
        existing_url = (
            url.replace("/en/postings/", "/postings/")
            if provider == "pinpoint"
            else url.replace("backend-engineer", "old-title") + "/applications/new"
        )
    elif existing == "wrong_path":
        existing_url = url + "/applications/other"
    elif existing == "other_tenant":
        existing_url = existing_url.replace("https://acme.", "https://other.")
    elif existing == "other_posting":
        existing_url = (
            existing_url.replace(str(PINPOINT), str(fixture.POST))
            if provider == "pinpoint"
            else existing_url.replace("123456", "123457")
        )
    book.rows["US Needs Review"].append(["Manual", "Acme", existing_url, "manual"])
    if existing.startswith("same_"):
        with pytest.raises(RetryableDestinationConflict, match="already visible"):
            fixture._finish_preview(repo, book, scope, receipt)
        assert book.appends == []
        assert DailyBatchStore(repo).export_journal(receipt.batch_id) == (None, None)
        assert DailyBatchStore(repo).get(receipt.batch_id, preview=True).status == "prepared"
    else:
        result = fixture._finish_preview(repo, book, scope, receipt)
        assert result.status == "delivered"
        assert book.appends == ["US Needs Review"]
        assert book.rows["US Needs Review"][-1] == [
            "Backend Engineer",
            "Acme",
            url,
            REVIEW_DISPOSITION,
        ]
    assert ClientDeliveryProfileStore(repo).delivered_today(scope[2]) == 0
    with repo.connect() as c:
        for table in ("exports", "group_deliveries", "destination_observed_links"):
            assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
