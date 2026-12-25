"""Real isolated CLI/routing with synthetic transports; no workflow/upload."""
from __future__ import annotations

import hashlib
import json
import socket
import stat
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_headcountlabs_verify import NOW, _hcl_record

from job_scout import headcountlabs_verify as verify
from job_scout import private_link_report as crypto

RUN = 987654321
CANARY = "SYNTHETIC-PRIVATE-ERROR"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*_args, **_kwargs):
        pytest.fail("private link report test forbids sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr("job_scout.headcountlabs.time.sleep", lambda _duration: None)
    for name in (*crypto._PRIVATE_FORBIDDEN_ENV, "JOBSIFT_PERSISTENCE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    for key, value in {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": str(RUN), "GITHUB_RUN_ATTEMPT": "1",
                       "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
                       "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_ID": "1356268330",
                       "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_WORKFLOW": "Review source search",
                       "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main",
                       "GITHUB_SHA": "a"*40, "GITHUB_WORKFLOW_SHA": "a"*40}.items():
        monkeypatch.setenv(key, value)


def run_with_mock(scenario, *, tmp_path, recipient=None, max_records=25, max_employer_requests=15, forms=True, invoke=None):
    hcl_calls = []
    employer_calls = []
    num = 20 if scenario == "saturated" else 0 if scenario == "empty" else 1 if scenario in {"cross_closed", "cross_stale", "cross_wrong_region"} else 2
    detail_attempts = {}

    def hcl(request):
        hcl_calls.append((request.method, str(request.url)))
        assert request.method == "GET"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        scope = request.url.params["country"]
        assert scope in {"US", "DE"}
        if request.url.path == "/v1/jobs/count":
            count = (20 if scope == "US" else 1) if scenario == "reclaim" else num
            return httpx.Response(200, json={"count": count})
        assert request.url.path == "/v1/jobs"
        if scope == "DE" and scenario == "index_network":
            raise httpx.ConnectError(CANARY, request=request)
        group = 1 if scope == "US" else 2
        limit = int(request.url.params["limit"])
        records = []
        for n in range(limit):
            actual_group, actual_n = group, n
            alias = False
            if scenario in {"cross_closed", "cross_closed_distinct", "cross_stale", "cross_stale_distinct", "cross_wrong_region"} and group == 2 and n == 0:
                actual_group, actual_n, alias = 1, 0, True
            if scenario in {"same_region_closed", "same_region_reworded"} and group == 1 and n == 1:
                actual_group, actual_n, alias = 1, 0, True
            posting = 700000000000 + actual_group * 100 + actual_n
            board_n = 0 if scenario in {"cross_closed_distinct", "cross_stale_distinct"} and group == 1 and n == 1 else actual_n
            url = f"https://jobs.smartrecruiters.com/G{actual_group}Board{board_n}/{posting}-{'changed-slug' if alias else 'synthetic-role'}"
            records.append(_hcl_record(f"synthetic-private-index-{group}-{n}", url, "smartrecruiters",
                                       employer=f"Synthetic {actual_group}-{actual_n}", country=scope))
        return httpx.Response(200, json={"data": records, "next_cursor": "synthetic-next" if scenario == "saturated" else None},
                              headers={"X-Data-Records-Charged": str(limit)})

    def ats(request):
        employer_calls.append(str(request.url))
        assert request.method == "GET" and len(employer_calls) <= max_employer_requests
        if request.url.host == "api.smartrecruiters.com":
            board, posting = request.url.path.split("/")[-3::2]
            group, n = int(board[1]), int(board.split("board")[1])
            canonical = f"https://jobs.smartrecruiters.com/G{group}Board{n}/{posting}-synthetic-role"
            detail_attempts[posting] = detail_attempts.get(posting, 0) + 1
            if scenario in {"cross_closed", "cross_closed_distinct", "same_region_closed"} and group == 1 and n == 0 and detail_attempts[posting] == 2:
                return httpx.Response(410)
            if scenario == "same_region_reworded" and group == 1 and n == 0 and detail_attempts[posting] == 2:
                canonical = canonical.replace("synthetic-role", "changed-slug")
            if scenario == "unexpected":
                raise RuntimeError(CANARY)
            when = NOW - timedelta(hours=80 if scenario == "stale" or (
                scenario in {"cross_stale", "cross_stale_distinct"} and group == 1 and n == 0 and detail_attempts[posting] == 2
            ) else 8)
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": when.isoformat(), "postingUrl": canonical, "applyUrl": canonical + "/apply",
                "company": {"identifier": f"G{group}Board{n}", "name": f"Synthetic {group}-{n}"},
                "location": {"country": "us" if group == 1 else "de", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": f"Remote software engineer role {group}-{n}"}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        if scenario == "throttled" and "G1Board" in str(request.url):
            return httpx.Response(429, headers={"Retry-After": "60"})
        if scenario == "form_network" and "G1Board1" in str(request.url):
            raise httpx.ConnectError(CANARY, request=request)
        if scenario == "mixed" and "G1Board1" in str(request.url):
            return httpx.Response(410)
        if scenario == "mixed" and "G2Board1" in str(request.url):
            return httpx.Response(200, text="<p>Form unproven</p>", headers={"Content-Type": "text/html"})
        if scenario == "redirect_bound" and "G1Board0" in str(request.url) and request.url.path.endswith("/apply"):
            return httpx.Response(302, headers={"Location": str(request.url).removesuffix("/apply")})
        return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                              headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(hcl)) as hc, httpx.Client(transport=httpx.MockTransport(ats)) as ac:
        kwargs = {"api_key": "jc_live_synthetic", "now": NOW, "hcl_client": hc, "ats_client": ac,
                  "check_application_forms": forms, "europe_rehearsal_countries": ["DE"],
                  "max_records": max_records, "max_employer_requests": max_employer_requests, "output": tmp_path / "aggregate.json"}
        if recipient is not None:
            kwargs.update(private_report_recipient=recipient, private_report_output=tmp_path / "private.enc",
                          private_report_run_id=RUN, private_report_attempt=1)
        result = invoke(kwargs) if invoke is not None else verify.run_live_job_level_check(**kwargs)
    return result, hcl_calls, employer_calls


def unpack(key, path):
    return crypto.open_private_link_report(key, path.read_bytes(), run_id=RUN, attempt=1)


def test_actual_dual_private_capture_and_default_request_parity(tmp_path):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, legacy_hcl, legacy_ats = run_with_mock("mixed", tmp_path=a)
    key = crypto.generate_recipient_key()
    report, hcl, ats = run_with_mock("mixed", tmp_path=b, recipient=crypto.recipient_public_key(key))
    assert hcl == legacy_hcl and ats == legacy_ats
    assert report["status"] == legacy["status"] == "success"
    # Every legacy counter stays identical; private mode removes posting IDs
    # even from ephemeral aggregate and adds only two static fields.
    for region in ("us", "eu"):
        legacy["regions"][region].pop("application_proof_postings")
    assert {k: v for k, v in report.items() if k not in {"private_report_status", "private_report_rows"}} == legacy
    assert report["private_report_status"] == "sealed" and report["private_report_rows"] == 3
    envelope = b / "private.enc"
    rows = unpack(key, envelope)
    assert stat.S_IMODE(envelope.stat().st_mode) == 0o600
    assert {(r.region, r.disposition, r.application_form_visible) for r in rows} == {
        ("us", "employer_verified", True), ("eu", "employer_verified", True), ("eu", "review", False),
    }
    assert all(r.url.endswith("/apply") for r in rows if r.application_form_visible)
    assert all("G1Board1" not in r.url for r in rows)  # exact form 410 excluded
    assert "synthetic-private-index" not in (b / "aggregate.json").read_text()
    assert "application_proof_postings" not in (b / "aggregate.json").read_text()
    assert not any(r.url in (b / "aggregate.json").read_text() or r.url.encode() in envelope.read_bytes() for r in rows)
    assert {p.name for p in b.iterdir()} == {"private.enc", "aggregate.json"}


def test_bounded_saturated_run_and_no_forms_do_not_change_caps(tmp_path):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, hcl1, ats1 = run_with_mock("saturated", tmp_path=a, forms=False)
    key = crypto.generate_recipient_key()
    report, hcl2, ats2 = run_with_mock("saturated", tmp_path=b, recipient=crypto.recipient_public_key(key), forms=False)
    assert hcl1 == hcl2 and ats1 == ats2
    assert report["api_records_consumed"] == legacy["api_records_consumed"] <= 25
    assert report["employer_requests_sent"] == legacy["employer_requests_sent"] <= 15
    assert report["status"] == legacy["status"] == "bounded_complete"
    rows = unpack(key, b / "private.enc")
    assert rows and all(r.disposition == "review" and not r.application_form_visible for r in rows)


@pytest.mark.parametrize("scenario,remaining", [("cross_closed", 0), ("cross_closed_distinct", 2), ("same_region_closed", 2)])
def test_authoritative_exact_detail_closure_withdraws_prior_private_selection_only(tmp_path, scenario, remaining):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, hcl1, ats1 = run_with_mock(scenario, tmp_path=a)
    key = crypto.generate_recipient_key()
    report, hcl2, ats2 = run_with_mock(scenario, tmp_path=b, recipient=crypto.recipient_public_key(key))
    assert hcl1 == hcl2 and ats1 == ats2
    assert report["status"] == legacy["status"] == "success"
    assert sum(region["dispositions"].get("rejected_closed", 0) for region in report["regions"].values()) == 1
    assert report["private_report_rows"] == remaining
    if not remaining:
        assert report["private_report_status"] == "withheld" and not (b / "private.enc").exists()
    else:
        rows = unpack(key, b / "private.enc")
        assert all("700000000100" not in r.url for r in rows)
        assert len(rows) == remaining
        if scenario == "cross_closed_distinct":
            assert any("G1Board0/700000000101" in r.url for r in rows)


@pytest.mark.parametrize("scenario,remaining", [("cross_stale", 0), ("cross_stale_distinct", 2)])
def test_later_exact_authoritative_stale_detail_withdraws_prior_fresh_private_row(tmp_path, scenario, remaining):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, hcl1, ats1 = run_with_mock(scenario, tmp_path=a)
    key = crypto.generate_recipient_key()
    report, hcl2, ats2 = run_with_mock(scenario, tmp_path=b, recipient=crypto.recipient_public_key(key))
    assert hcl1 == hcl2 and ats1 == ats2
    assert report["status"] == legacy["status"] == "success"
    assert report["regions"]["us"]["eligible_review_count"] >= 1
    assert report["regions"]["eu"]["dispositions"]["rejected_stale"] == 1
    assert report["private_report_rows"] == remaining
    if remaining:
        rows = unpack(key, b / "private.enc")
        assert all("700000000100" not in r.url for r in rows)
        assert any("G1Board0/700000000101" in r.url for r in rows)
    else:
        assert report["private_report_status"] == "withheld" and not (b / "private.enc").exists()


def test_later_other_region_mismatch_not_mistaken_for_stale_detail(tmp_path):
    key = crypto.generate_recipient_key()
    report, _, _ = run_with_mock("cross_wrong_region", tmp_path=tmp_path, recipient=crypto.recipient_public_key(key))
    rows = unpack(key, tmp_path / "private.enc")
    assert report["regions"]["eu"]["dispositions"]["rejected_brief"] == 1
    assert len(rows) == 1 and rows[0].region == "us" and rows[0].application_form_visible


def test_form_proof_not_reused_for_changed_selected_url_pair(tmp_path):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, hcl1, ats1 = run_with_mock("same_region_reworded", tmp_path=a)
    key = crypto.generate_recipient_key()
    report, hcl2, ats2 = run_with_mock("same_region_reworded", tmp_path=b, recipient=crypto.recipient_public_key(key))
    assert hcl1 == hcl2 and ats1 == ats2
    assert report["status"] == legacy["status"] == "success"
    us_forms = [url for url in ats2 if "jobs.smartrecruiters.com/G1Board0/" in url]
    assert len(us_forms) == 1 and us_forms[0].endswith("synthetic-role/apply")
    rows = unpack(key, b / "private.enc")
    us = [r for r in rows if r.region == "us"]
    assert len(us) == 1 and us[0].url.endswith("changed-slug")
    assert us[0].disposition == "review" and not us[0].application_form_visible
    assert len([r for r in rows if r.region == "eu" and r.application_form_visible]) == 2


@pytest.mark.parametrize("scenario", ["redirect_bound", "reclaim"])
def test_form_visible_rows_use_observed_final_url_including_reclaimed_slack(tmp_path, scenario):
    a, b = tmp_path / "default", tmp_path / "private"
    a.mkdir()
    b.mkdir()
    legacy, hcl1, ats1 = run_with_mock(scenario, tmp_path=a)
    key = crypto.generate_recipient_key()
    report, hcl2, ats2 = run_with_mock(scenario, tmp_path=b, recipient=crypto.recipient_public_key(key))
    assert hcl1 == hcl2 and ats1 == ats2 and len(ats2) <= 15
    assert report["status"] == legacy["status"] == "success"
    rows = unpack(key, b / "private.enc")
    positives = [r for r in rows if r.application_form_visible]
    assert positives and all(r.disposition == "employer_verified" and r.url in ats2 for r in positives)
    if scenario == "redirect_bound":
        matched = [r for r in positives if "G1Board0" in r.url]
        assert len(matched) == 1 and matched[0].url.endswith("synthetic-role")  # final 200, not initial /apply
    else:
        assert report["regions"]["us"]["employer_requests_sent"] > 8  # reclaimed peer slack
        assert report["regions"]["eu"]["employer_requests_sent"] == 2
        assert len([r for r in positives if r.region == "us"]) > 2


def test_unbound_detail_negative_holds_only_possible_scope():
    workday_url = "https://synthetic.wd1.myworkdayjobs.com/en-US/Careers/job/Anywhere/Role_R12345"
    record = _hcl_record("synthetic", workday_url, "workday", employer="Synthetic", country="US")
    lead = verify.extract_headcountlabs_lead(record, region="us", allowed_countries={"US"})
    assert lead.ats_candidate is not None and lead.external_path == "/job/Anywhere/Role_R12345"
    result = verify.LeadVerificationResult("synthetic", "us", "Synthetic", "Software Engineer", "workday", lead.provider_posting_id,
                                           workday_url, "closed_at_employer", 1)
    negative = verify._private_detail_negative(lead, result)
    assert negative.board is not None and negative.posting is None
    # Closed Workday route has no official requisition ID. Don't guess it
    # from an index suffix, or claim another path on this board is safe.
    candidate = verify._PrivateSelectedCandidate("id", "workday", negative.board, "OTHER-REQ", workday_url, None)
    assert negative.matches(candidate)
    assert not negative.matches(verify._PrivateSelectedCandidate("id2", "workday", "other-board", "OTHER-REQ", workday_url, None))
    assert not negative.matches(verify._PrivateSelectedCandidate("id3", "lever", "other-board", "other-id", workday_url, None))
    unbound = verify._private_detail_negative(verify.replace(lead, ats_candidate=None), result)
    assert unbound.board is None and unbound.matches(candidate)


def test_known_partial_throttle_preserves_only_already_selected_evidence(tmp_path):
    key = crypto.generate_recipient_key()
    report, _, calls = run_with_mock("throttled", tmp_path=tmp_path, recipient=crypto.recipient_public_key(key))
    assert report["status"] == "partial" and report["reason"] == "employer_verification_incomplete"
    assert report["regions"]["eu"]["employer_requests_sent"] == 0
    assert not any("G2Board" in u or "g2board" in u for u in calls)
    assert report["private_report_status"] == "sealed"
    rows = unpack(key, tmp_path / "private.enc")
    assert rows and all(r.region == "us" and r.disposition == "review" and not r.application_form_visible for r in rows)


@pytest.mark.parametrize("scenario", ["index_network", "form_network", "empty", "stale"])
def test_unknown_error_or_no_typed_evidence_has_no_ciphertext(tmp_path, scenario):
    key = crypto.generate_recipient_key()
    report, _, _ = run_with_mock(scenario, tmp_path=tmp_path, recipient=crypto.recipient_public_key(key))
    assert report["private_report_status"] == "withheld" and report["private_report_rows"] == 0
    assert not (tmp_path / "private.enc").exists()
    assert CANARY not in (tmp_path / "aggregate.json").read_text()


def test_bad_key_and_incompatible_scope_rejected_before_credentials(tmp_path, monkeypatch):
    def fail(*_a, **_k):
        pytest.fail("invalid private request must not resolve provider credential")

    monkeypatch.setattr(verify, "resolve_api_key", fail)
    kwargs = {"private_report_output": tmp_path / "private.enc", "private_report_run_id": RUN, "private_report_attempt": 1}
    with pytest.raises(ValueError, match="private link report rejected"):
        verify.run_live_job_level_check(private_report_recipient="A"*43, europe_rehearsal_countries=["DE"], **kwargs)
    with pytest.raises(ValueError, match="private link report rejected"):
        verify.run_live_job_level_check(private_report_recipient=crypto.recipient_public_key(crypto.generate_recipient_key()), **kwargs)
    assert not (tmp_path / "private.enc").exists()


@pytest.mark.parametrize("scenario", ["mixed", "unexpected"])
def test_real_cli_context_and_local_output_no_leak(tmp_path, monkeypatch, capsys, scenario):
    original = verify.run_live_job_level_check
    key = X25519PrivateKey.from_private_bytes(hashlib.sha256(b"synthetic-hyphen-key-6").digest())
    recipient = crypto.recipient_public_key(key)
    assert recipient.startswith("-")
    def invoke(kwargs):
        # The actual CLI supplies private context, country scope and output;
        # only inject socket-free transport/clock/credential from this fixture.
        def actual(**cli_kwargs):
            if cli_kwargs["private_report_recipient"] != recipient:
                pytest.fail("recipient argument changed")
            cli_kwargs.update({k: kwargs[k] for k in ("api_key", "now", "hcl_client", "ats_client")})
            return original(**cli_kwargs)
        monkeypatch.setattr(verify, "run_live_job_level_check", actual)
        return verify.main(["verify-live", "--europe-rehearsal-countries", "DE", "--check-application-forms",
                            "--output", str(tmp_path / "aggregate.json"), "--private-report-output", str(tmp_path / "private.enc"),
                            f"--private-report-recipient={recipient}"])
    code, _, _ = run_with_mock(scenario, tmp_path=tmp_path, invoke=invoke)
    captured = capsys.readouterr()
    assert CANARY not in captured.out + captured.err and "jobs.smartrecruiters.com" not in captured.out + captured.err
    assert recipient not in captured.out + captured.err
    if scenario == "unexpected":
        assert code == 2 and captured.err.strip() == "Private link report rejected."
        assert not (tmp_path / "private.enc").exists()
    else:
        assert code == 0 and json.loads(captured.out)["private_report_status"] == "sealed"
        assert unpack(key, tmp_path / "private.enc")


def test_cli_invalid_hosted_context_rejected_without_run(tmp_path, monkeypatch, capsys):
    key = crypto.generate_recipient_key()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(verify, "run_live_job_level_check", lambda **_: pytest.fail("no run"))
    assert verify.main(["verify-live", "--europe-rehearsal-countries", "DE", f"--private-report-recipient={crypto.recipient_public_key(key)}", "--private-report-output", str(tmp_path / "private.enc")]) == 2
    assert capsys.readouterr().err.strip() == "Private link report rejected."
    assert not (tmp_path / "private.enc").exists()


@pytest.mark.parametrize("name,value", [
    ("JOBSIFT_PERSISTENCE_BACKEND", "postgres"), ("NEON_DATABASE_URL", "SYNTHETIC-PROD-NEON"),
    ("TURSO_DATABASE_URL", "SYNTHETIC-PROD-TURSO"), ("TURSO_AUTH_TOKEN", "SYNTHETIC-PROD-TOKEN"),
    ("GOOGLE_SERVICE_ACCOUNT_JSON", "SYNTHETIC-PROD-SHEET"), ("HTTPS_PROXY", "SYNTHETIC-PROXY"),
    ("GITHUB_REPOSITORY", "foreign/repo"), ("GITHUB_WORKFLOW_REF", "foreign/ref"),
    ("GITHUB_WORKFLOW_SHA", "b"*40), ("GITHUB_ACTIONS", "false"), ("GITHUB_RUN_ID", "0001"),
])
def test_private_scope_holds_inherited_production_or_foreign_context_before_credentials(tmp_path, monkeypatch, capsys, name, value):
    def forbidden(*_a, **_k):
        pytest.fail("production/credential/source path reached")

    monkeypatch.setenv(name, value)
    monkeypatch.setattr(verify, "resolve_api_key", forbidden)
    monkeypatch.setattr(verify, "create_repository", forbidden)
    key = crypto.generate_recipient_key()
    assert verify.main(["verify-live", "--europe-rehearsal-countries", "DE", f"--private-report-recipient={crypto.recipient_public_key(key)}", "--private-report-output", str(tmp_path / "private.enc")]) == 2
    output = capsys.readouterr()
    assert output.out == "" and output.err.strip() == "Private link report rejected."
    assert not (tmp_path / "private.enc").exists()


def test_private_route_uses_disposable_sqlite_even_without_default_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "create_repository", lambda *_a, **_k: pytest.fail("default factory must not run for private path"))
    key = crypto.generate_recipient_key()
    report, _, _ = run_with_mock("mixed", tmp_path=tmp_path, recipient=crypto.recipient_public_key(key))
    assert report["private_report_status"] == "sealed" and unpack(key, tmp_path / "private.enc")
