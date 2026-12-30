"""Protected caller exercise with fictional employer data and loopback PostgreSQL."""
from __future__ import annotations

import hashlib
import json
import socket
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import test_teamtailor_board_publication as board
from test_countable_delivery_native import _LOCAL_DB, pytestmark
from test_postgres_integration import migration_database  # noqa: F401
from test_private_board_fixture_authority import count_claims, fixture, indexed
from test_teamtailor_private_review import BOARD, DETAIL, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout import managed_recurring_verification as runner
from job_scout import teamtailor_private_review
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.managed_employer_access import CurrentEmployerAccess, EmployerReview
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.publication_grant_policy import load_publication_grant_bytes
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.shared_index_journal import IndexJournalHeld

__all__ = ["pytestmark"]


@pytest.mark.parametrize("case", ["index", "board", "closed", "revoked", "revoked_after_form",
                                  "auto_index", "auto_board", "auto_revoked", "auto_missing", "auto_overlap", "auto_revoke_at_claim"])
def test_current_private_grant_uses_only_its_exact_approved_form(
    migration_database, monkeypatch, tmp_path, case,  # noqa: F811
):
    import psycopg
    from psycopg.rows import dict_row

    assert migration_database == _LOCAL_DB
    def deny(*args, **kwargs):
        pytest.fail("live network forbidden")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    now = datetime.now(UTC)
    hour = now.replace(minute=0, second=0, microsecond=0)
    expiry = min(hour + timedelta(hours=1), now + timedelta(minutes=10))
    if expiry - now < timedelta(seconds=5):
        pytest.skip("hourly boundary")
    monkeypatch.setattr(board, "NOW", now)
    native = PostgresRepository(_LOCAL_DB, initialized_only=True)
    brief, sheet, dest, template, old, _ = fixture(native, monkeypatch, tmp_path)
    automatic = case.startswith("auto_")
    board_only = case in ("board", "auto_board")
    if automatic:
        profiles = runner.ClientDeliveryProfileStore(native)
        prior = profiles.get(brief.client_id, dest.destination_id)
        profile = profiles.upsert(client_id=brief.client_id, destination_id=dest.destination_id,
            sourcing_plan_id=prior.sourcing_plan_id, daily_quota=5, timezone="UTC", status="active",
            delivery_mode="auto")
        managed = runner.OperatorClientStore(native).get_for_profile(brief.client_id, dest.destination_id)

    raw = json.dumps({**json.loads(old.policy_bytes), "expires_at": expiry.isoformat(),
                      "board_discovery_enabled": board_only or case == "auto_overlap", "delivery_mode": "auto" if automatic else "review"}).encode()
    grant = load_publication_grant_bytes(raw, hashlib.sha256(raw).hexdigest(), database=tmp_path / "unused",
        output=tmp_path / "unused-out", client_id=template.client_id, profile_id=template.profile_id, now=now)
    run = VerifiedRecurringRun(123, "d"*40, hour, "manual" if case == "index" else "primary", now)
    registry = {"greenhouse:fictional": "Synthetic"}
    sha = provisioning_payload_sha256(registry)
    snapshot = RecurringRegistrySnapshot(tuple(registry.items()), "a"*64, None, sha, "mixed", False, now)
    reviewed = EmployerReview("teamtailor", BOARD, "a"*64, "b"*64, now, expiry)
    access = CurrentEmployerAccess(run, "us", sha, raw, "c"*64, (reviewed,))
    assert BOARD not in repr(access) and BOARD not in repr(reviewed)
    calls = []
    def send(_, request):
        calls.append(str(request.url))
        assert request.method == "GET" and not {"cookie", "authorization"}.intersection(request.headers)
        if str(request.url) == board.FEED:
            return httpx.Response(200, text="<rss><channel>"+board.feed_item(URL)+"</channel></rss>")
        if str(request.url) == URL:
            stamp = (now - timedelta(hours=1)).isoformat()
            return page({**DETAIL, "datePosted": stamp}, extra=ANCHOR, published=stamp, modified=now.isoformat())
        assert str(request.url) == APPLY
        if case == "closed":
            return httpx.Response(410)
        return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})

    def policy(_, **kwargs):
        w = kwargs["profile_witness"]
        return VerifiedStandingHeadcountScope(
            run, "e"*64, expiry, w.stored_brief_sha256, w.stable_brief_sha256, w.profile_control_sha256,
            w.managed_revision, "us", 50, True, True, True, True, True, sha, snapshot, now,
        )

    def source(scope, **kwargs):
        calls.append("list")
        leads = () if board_only else (indexed(brief),)
        return RecurringDiscoveryPage(hour, leads, (), (), _scope=scope)

    monkeypatch.setattr(runner.DeferredReviewStore, "stash", lambda *args, **kw: pytest.fail("unapproved Review write"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(runner, "verify_recurring_run", lambda *a, **kw: run)
    monkeypatch.setattr(runner, "parse_standing_headcount_policy", policy)
    monkeypatch.setattr(runner, "produce_recurring_page", source)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")

    def connect(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        return psycopg.connect(database_url, **kwargs)

    with SequentialCountedRepositorySession(
        controlled_connector=connect, database_url=_LOCAL_DB, row_factory=dict_row,
        clock=time.monotonic, deadline=time.monotonic()+60, max_leases=64,
    ):
        repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
        options = {}
        claims = []
        if automatic and case != "auto_missing":
            from uuid import uuid4

            witness = runner.CurrentStandingAutomaticPublication(
                "c"*64, run.run_id, run.head, run.original_hour, grant.client_id, grant.profile_id,
                dest.destination_id, dest.config_sha256, dest.spreadsheet_id, dest.sheet_id,
                runner.recurring_profile_control_sha256(profile, dest.config_sha256),
                managed.brief_revision, managed.brief_sha256, sha, grant.reservation_id,
                grant.reservation_sha256, str(uuid4()), "d"*64, 5, 1, now, expiry,
                "append_one_with_date" if runner.DELIVERED_ON in dest.column_mapping else "append_one")
            def claim(actual, authority, operation, session):
                assert actual == run and authority == witness
                claims.append(operation)
                return True

            _fake_google(monkeypatch, sheet)
            options.update(standing_publication=witness, claim_publication=claim,
                authorize_publication=lambda *_: not (case == "auto_revoked" and URL in calls))

        def invoke(permission):
            return runner.run_admitted_verification(
                repository=repo, env={}, **options, raw_policy=b"fixture", policy_sha256="a"*64,
                account_witness=None, registry=snapshot, grant=grant, review_key=KEY,
                authorize=lambda *args: False if (
                    case == "revoked" and URL in calls or case == "revoked_after_form" and APPLY in calls
                    or case == "auto_revoke_at_claim" and claims
                ) else permission,
                installation_token="fixture", account_key="fixture", checkpoint_key=b"k"*32,
            )

        for invalid in (True, old, replace(access, region="eu"), replace(access, publication_policy=raw+b" "),
                        replace(access, run=replace(run, run_id=456)), replace(access, reviews=()),
                        replace(access, reviews=(replace(reviewed, board="other"),)),
                        replace(access, reviews=(replace(reviewed, terms_sha256="0"*64),)),
                        replace(access, reviews=(replace(reviewed, valid_until=now),))):
            with pytest.raises(IndexJournalHeld):
                invoke(invalid)
        assert not calls and count_claims(repo) == 0
        if case == "auto_missing":
            with pytest.raises(IndexJournalHeld):
                invoke(access)
            assert not calls and not claims and count_claims(repo) == 0
            return
        if case == "auto_revoke_at_claim":
            with pytest.raises(IndexJournalHeld):
                invoke(access)
            assert len(claims) == 1
        elif case == "auto_revoked":
            with pytest.raises(IndexJournalHeld):
                invoke(access)
            assert calls == ["list", URL] and not claims
        elif case.startswith("revoked"):
            try:
                held = invoke(access)
                assert held.prepared == 0
            except IndexJournalHeld:
                pass
            assert calls == ["list", URL] + ([APPLY] if case == "revoked_after_form" else [])
        else:
            result = invoke(access)
            expected = ["list", *([board.FEED] if board_only else []), URL, APPLY]
            if case == "auto_overlap":
                expected.append(board.FEED)
            assert calls == expected
            assert result.prepared == int(case != "closed") and result.employer_requests == len(calls)-1
            if automatic:
                assert len(claims) == result.confirmed_rows == 1
        assert count_claims(repo) == 1
        assert sheet.append_calls == int(case in {"auto_index", "auto_board", "auto_overlap"})
        assert not teamtailor_private_review.TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS


def _fake_google(monkeypatch, sheet):
    import google.auth
    import google.auth.transport.requests

    root = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet.spreadsheet}"
    props = {"sheetId": sheet.sheet_id, "title": sheet.title}

    class Session:
        def get(self, url, *, params, allow_redirects, **kwargs):
            assert url == root and not allow_redirects
            tab = {"properties": props}
            if "ranges" in params:
                assert params["ranges"] == f"'{sheet.title}'"
                tab["data"] = [{"rowData": [
                    {"values": [{"formattedValue": value} if value else {} for value in row]}
                    for row in sheet.values
                ]}]
            return httpx.Response(200, request=httpx.Request("GET",url),
                                  json={"spreadsheetId": sheet.spreadsheet,"sheets":[tab]})

        def post(self, url, *, json, allow_redirects, **kwargs):
            assert url == root + ":batchUpdate" and not allow_redirects
            assert not sheet.append_calls
            request, = json["requests"]
            append = request["appendCells"]
            assert append["sheetId"] == sheet.sheet_id
            row, = append["rows"]
            values = [cell["userEnteredValue"]["stringValue"] for cell in row["values"]]
            assert APPLY in values
            sheet.append_table_rows(sheet.spreadsheet, sheet.title, [values])
            return httpx.Response(200, request=httpx.Request("POST",url),json={})

    monkeypatch.setattr(google.auth, "default", lambda **kwargs: (object(), None))
    monkeypatch.setattr(google.auth.transport.requests, "AuthorizedSession",
                        lambda credentials, max_refresh_attempts: Session() if max_refresh_attempts == 0 else None)
