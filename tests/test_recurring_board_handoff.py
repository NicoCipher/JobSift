"""Exercise the existing scoped board route after one settled, bounded index page."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import mixed_setup
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_teamtailor_board_publication import FEED, OTHER_APPLY, OTHER_URL, feed_item
from test_teamtailor_discovery_preparation import repo  # noqa: F401
from test_teamtailor_private_review import BOARD, POST, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import (
    recurring_profile_control_sha256,
    route_precharged_page,
)
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.teamtailor_discovery_preparation import TeamtailorDiscoveryPreparation


def _records(case):
    if case == "compact":
        from test_private_delivery_receiver import CANONICAL
        from test_private_delivery_receiver import POST as SMART_ID
        item = _hcl_record("compact", CANONICAL, "smartrecruiters", country="US", source_posting_id=SMART_ID)
        item["postings"][0]["application_url"]["value"] = CANONICAL + "/apply"
        return [item]
    if case == "core":
        return [_hcl_record(f"core-{n}", f"https://job-boards.greenhouse.io/fixture/jobs/{90000+n}",
                            "greenhouse", country="US", source_posting_id=str(90000+n)) for n in range(5)]
    if case not in {"same", "throttle", "soft", "closed", "sibling", "resume"}:
        return []
    record = _hcl_record("indexed", URL, "teamtailor", country="US", source_posting_id=POST)
    record["postings"][0]["application_url"]["value"] = APPLY
    if case in {"soft", "closed", "sibling"}:
        record["locations"][0]["value"]["country"] = "GB"
    if case == "closed":
        record["postings"][0]["latest_application_check"]["result"] = "closed"
    if case == "sibling":
        second = _hcl_record("indexed", OTHER_URL, "teamtailor", country="US", source_posting_id="123457")
        second["postings"][0]["application_url"]["value"] = OTHER_APPLY
        second["postings"][0]["latest_application_check"]["result"] = "closed"
        return [record, second]
    return [record]


@pytest.mark.parametrize(("case", "cap", "expected", "selected"), [
    ("compact", 5, [FEED, URL, APPLY], 1),
    ("empty", 5, [FEED, URL, APPLY], 1),
    ("same", 5, [URL, APPLY, FEED], 1),
    ("soft", 5, [FEED, URL, APPLY], 1),
    ("closed", 5, [FEED], 0),
    ("sibling", 5, [FEED], 0),
    ("throttle", 5, [URL], 0),
    ("stale", 5, [FEED], 0),
    ("closed_form", 5, [FEED, URL, APPLY], 0),
    ("no_grant", 5, [], 0),
    ("verification_only", 5, [], 0),
    ("too_small", 2, [], 0),
    ("core", 5, ["core", "core", FEED, URL, APPLY], 1),
    ("resume", 3, [FEED, URL, APPLY], 1),
])
def test_recurring_scoped_board_reuses_same_page_budget_and_receipt(
        repo, monkeypatch, tmp_path, case, cap, expected, selected):  # noqa: F811
    brief, sheet, dest, prior = mixed_setup(repo, monkeypatch, tmp_path, cap=5)
    grant = replace(prior, provider_boards=(("teamtailor", frozenset({BOARD})),),
                    board_discovery_enabled=case != "no_grant",
                    reservation_id=str(uuid4()), reservation_sha256="f"*64)
    store = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
    prep = TeamtailorDiscoveryPreparation(repo, grant, store, database=Path(repo.path), clock=lambda: NOW)
    profile = ClientDeliveryProfileStore(repo).get(brief.client_id, dest.destination_id)
    approved = {"greenhouse:fixture": "Synthetic"}
    if case == "compact":
        from test_private_delivery_receiver import BOARD as SMART_BOARD
        approved[f"smartrecruiters:{SMART_BOARD}"] = "Synthetic"
    digest = provisioning_payload_sha256(approved)
    snapshot = RecurringRegistrySnapshot(tuple(approved.items()), "a"*64, None, digest, "mixed", False, NOW)
    run = VerifiedRecurringRun(1, "b"*40, NOW, "manual" if case == "empty" else "primary", NOW)
    scope = VerifiedStandingHeadcountScope(
        run, "c"*64, NOW+timedelta(minutes=30), grant.brief_sha256, _stable_brief_fingerprint(brief),
        recurring_profile_control_sha256(profile, grant.destination_sha256), prep.registration.brief_revision,
        "us", 50, True, True, True, True, True, digest, snapshot,
    )
    leads = tuple(extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=brief)
                  for record in _records(case))
    settled = RecurringDiscoveryPage(NOW, leads, (), (), _scope=scope)
    calls = []

    def respond(request):
        assert request.method == "GET"
        if request.url.host == "boards-api.greenhouse.io":
            calls.append("core")
            return httpx.Response(404)
        calls.append(str(request.url))
        if str(request.url) == FEED:
            item = feed_item(URL, hours=73 if case == "stale" else 1)
            return httpx.Response(200, text=f"<rss><channel>{item}</channel></rss>")
        if str(request.url) == URL:
            return httpx.Response(429) if case == "throttle" else page(extra=ANCHOR)
        if str(request.url) == APPLY:
            return (httpx.Response(410) if case == "closed_form" else
                    httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"}))
        pytest.fail("unexpected transport")

    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
        args = {"preparation": prep, "approved_companies": approved, "brief": brief, "client": client,
                    "now": NOW, "max_employer_requests": cap, "prepare_native": case != "verification_only"}
        result = route_precharged_page(settled, scope, **args)
        with pytest.raises(IndexJournalHeld):
            route_precharged_page(settled, scope, **args)
    assert calls == expected
    assert result["employer_requests_sent"] == len(calls) <= cap
    assert result.get("native_prepared", 0) == selected
    assert result.get("board_publication_requests", 0) == (len(calls)-calls.index(FEED) if FEED in calls else 0)
    if case == "resume":
        assert result["retry_required"] == 0
    receipt = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert (receipt.selected_count if receipt else 0) == selected
    if selected:
        assert len(receipt.request.employer_publication_proofs) == 1
        assert receipt.request.employer_publication_proofs[0].source == "teamtailor"
    assert sheet.append_calls == 0


@pytest.mark.skipif(not POSTGRES_URL, reason="disposable PostgreSQL required")
def test_each_registration_uses_one_fresh_read_lease(migration_database, monkeypatch, tmp_path):  # noqa: F811
    from contextlib import contextmanager

    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    brief, _, dest, grant = mixed_setup(native, monkeypatch, tmp_path)
    store = DeferredReviewStore(native, profile_id=grant.profile_id, key=KEY)
    connect = native.connect
    checks = []

    @contextmanager
    def count_reads():
        with connect() as connection:
            try:
                yield connection
            finally:
                checks.append(connection.execute("SHOW transaction_read_only").fetchone()[0])

    monkeypatch.setattr(native, "connect", count_reads)
    prep = TeamtailorDiscoveryPreparation(native, grant, store, database=Path(native.path), clock=lambda: NOW)
    assert prep.active(brief)
    assert checks == ["on", "on"]
    assert store.repository is native
    controls = ClientDeliveryProfileStore(PostgresRepository(migration_database, initialized_only=True))
    controls.update_controls(controls.get(brief.client_id, dest.destination_id), status="paused")
    assert not prep.active(brief)
    assert len(checks) == 3
