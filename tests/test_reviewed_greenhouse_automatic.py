import asyncio
import json
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import escape

import httpx
import pytest
from test_matcher import STRICT_US_PATH, make_job
from test_original_publication_batch import proof

from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.search_brief import load_search_brief
from validation.reviewed_greenhouse_manifest_v1 import automatic

EMPLOYER = "careers.exampleco.test"
BOARD = "exampleco"
JOB_ID = 8477852
OWNER = f"https://{EMPLOYER}/job?gh_jid={JOB_ID}"
FORM = f"https://job-boards.greenhouse.io/embed/job_app?for={BOARD}&token={JOB_ID}"
OBSERVED = FORM.replace("job-boards.greenhouse.io", "boards.greenhouse.io") + "&b=https://else.test"
OWNER_HTML = f'<iframe src="{escape(OBSERVED)}"></iframe>'.encode()
FORM_HTML = b'<form><button type="submit">Submit application</button></form>'


def approved(**changes):
    now = datetime.now(UTC)
    route = {
        "schema": "greenhouse-automatic-review-v1",
        "approved_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=1)).isoformat(),
        "owner_url": OWNER,
        "owner_ip": "93.184.216.34",
        "employer_host": EMPLOYER,
        "board": BOARD,
        "job_id": JOB_ID,
        "observed_iframe": OBSERVED,
        "application_url": FORM,
        "application_ip": "1.1.1.1",
    } | changes
    raw = json.dumps(route).encode()
    return raw, sha256(raw).hexdigest()


class Body(httpx.AsyncByteStream):
    def __init__(self, *pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece


def html(raw, *, status=200, headers=None, stream=None):
    fields = {"Content-Type": "text/html", "Content-Length": str(len(raw))} | (headers or {})
    return httpx.Response(status, headers=fields, stream=stream or Body(raw))


@pytest.fixture
def wire(monkeypatch):
    def reject_io(*args, **kwargs):
        raise AssertionError("fixture attempted actual network or database I/O")

    monkeypatch.setattr(socket, "create_connection", reject_io)
    monkeypatch.setattr(socket.socket, "connect", reject_io)
    monkeypatch.setattr(sqlite3, "connect", reject_io)

    def configure(*results):
        receipts = []
        remaining = iter(results)

        async def handle(request):
            receipts.append(request)
            assert request.method == "GET"
            assert "cookie" not in request.headers and "authorization" not in request.headers
            assert request.headers["accept-encoding"] == "identity"
            assert request.extensions["sni_hostname"] == request.headers["host"]
            outcome = next(remaining)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(automatic, "_make_transport", lambda: httpx.MockTransport(handle))
        return receipts

    return configure


def run(raw_pin=None, submitted=OWNER):
    raw, pin = raw_pin or approved()
    return asyncio.run(automatic.check_for_review(raw, pin, submitted))


def test_single_exact_candidate_uses_two_fixed_gets_without_cookies(wire):
    attempts = wire(html(OWNER_HTML, headers={"Set-Cookie": "trap=never"}), html(FORM_HTML))
    candidate = run()
    assert candidate["status"] == "review_candidate"
    assert candidate["apply_url"] == FORM and candidate["duplicate_check"] == "not_checked"
    assert candidate["review_key"] == f"greenhouse:{BOARD}:{JOB_ID}"
    assert "eligible" not in candidate and "posted_at" not in candidate and "open" not in candidate
    assert len(attempts) == 2
    assert [r.headers["host"] for r in attempts] == [EMPLOYER, "job-boards.greenhouse.io"]
    assert [r.url.host for r in attempts] == ["93.184.216.34", "1.1.1.1"]
    assert [r.url.raw_path for r in attempts] == [
        f"/job?gh_jid={JOB_ID}".encode(),
        f"/embed/job_app?for={BOARD}&token={JOB_ID}".encode(),
    ]


@pytest.mark.parametrize(("change", "submitted", "override_pin"), [
    ({}, OWNER, "0" * 64),
    ({}, OWNER.replace(EMPLOYER, "mirror.invalid"), None),
    ({}, OWNER + "&gh_jid=1", None),
    (
        {"owner_url": OWNER.replace("/job?", "/roles/../job?")},
        OWNER.replace("/job?", "/roles/../job?"),
        None,
    ),
    (
        {"owner_url": OWNER.replace("/job?", "/roles/%2e%2e/job?")},
        OWNER.replace("/job?", "/roles/%2e%2e/job?"),
        None,
    ),
    (
        {"owner_url": OWNER.replace("https:", "HTTPS:")},
        OWNER.replace("https:", "HTTPS:"),
        None,
    ),
    ({"board": "different"}, OWNER, None),
    ({"job_id": 1}, OWNER, None),
    ({"employer_host": "mirror.invalid"}, OWNER, None),
    ({"owner_ip": "127.0.0.1"}, OWNER, None),
    ({"application_ip": "169.254.169.254"}, OWNER, None),
    ({"application_url": FORM + "&b=https://else.test"}, OWNER, None),
    ({"expires_at": "2025-12-15T00:00:00+00:00"}, OWNER, None),
])
def test_bad_approval_or_submitted_identity_stops_before_any_check(
    wire, change, submitted, override_pin,
):
    attempts = wire()
    raw, pin = approved(**change)
    with pytest.raises(ValueError):
        run((raw, override_pin or pin), submitted)
    assert not attempts


@pytest.mark.parametrize(("side", "problem"), [
    ("employer", "redirect"),
    ("employer", "wrong_iframe"),
    ("employer", "timeout"),
    ("employer", "truncated"),
    ("application", "redirect"),
    ("application", "wrong_type"),
    ("application", "length_cap"),
    ("application", "stream_cap"),
    ("application", "encoded"),
    ("application", "incomplete"),
    ("application", "disabled"),
])
def test_unsafe_or_incomplete_capture_holds_without_retry(wire, monkeypatch, side, problem):
    monkeypatch.setattr(automatic, "_MAX_BODY", 1024)
    if problem == "redirect":
        bad = html(b"redirect", status=302, headers={"Location": "http://127.0.0.1/"})
    elif problem == "wrong_iframe":
        bad = html(OWNER_HTML.replace(BOARD.encode(), b"wrong"))
    elif problem == "timeout":
        bad = httpx.ReadTimeout("synthetic timeout")
    elif problem == "truncated":
        bad = html(OWNER_HTML, headers={"Content-Length": str(len(OWNER_HTML) + 1)})
    elif problem == "wrong_type":
        bad = html(FORM_HTML, headers={"Content-Type": "application/json"})
    elif problem == "length_cap":
        bad = html(FORM_HTML, headers={"Content-Length": "1025"})
    elif problem == "stream_cap":
        bad = html(b"", headers={"Content-Length": "1024"}, stream=Body(b"x" * 1024, b"a"))
    elif problem == "encoded":
        bad = html(FORM_HTML, headers={"Content-Encoding": "gzip"})
    elif problem == "disabled":
        bad = html(b'<form><button type="submit" disabled>Disabled</button></form>')
    else:
        bad = html(b"<p>HTML without an application form</p>")
    attempts = wire(bad) if side == "employer" else wire(html(OWNER_HTML), bad)
    with pytest.raises(ValueError):
        run()
    assert len(attempts) == (1 if side == "employer" else 2)


def test_total_deadline_and_no_default_invocation(wire, monkeypatch, capsys):
    attempts = wire()
    monkeypatch.setattr("sys.argv", ["automatic"])
    with pytest.raises(SystemExit):
        automatic.main()
    assert not attempts
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(automatic, "_TOTAL_SECONDS", 0.001)

    async def slow(_request):
        await asyncio.sleep(1)
        raise AssertionError("deadline did not stop capture")

    monkeypatch.setattr(automatic, "_make_transport", lambda: httpx.MockTransport(slow))
    with pytest.raises(ValueError, match="within the review limits"):
        run()


@pytest.mark.parametrize(("age", "description", "countries", "age_hold", "decision"), [
    (12, "Collaborate remotely from the US.", ["United States"], None, MatchDecision.STRONG_MATCH),
    (73, "Collaborate remotely from the US.", ["United States"], "stale_posting",
     MatchDecision.STRONG_MATCH),
    (None, "Collaborate remotely from the US.", ["United States"], "posting_age_unknown",
     MatchDecision.STRONG_MATCH),
    (12, "This role is Canada remote.", ["Canada"], None, MatchDecision.REJECT),
    (12, "Expected quarterly in-person team sessions.", ["United States"], None,
     MatchDecision.REJECT),
])
def test_good_application_route_does_not_override_existing_job_rules(
    wire, age, description, countries, age_hold, decision,
):
    wire(html(OWNER_HTML), html(FORM_HTML))
    candidate = run_under_employer(str(JOB_ID), employer_approval())
    now = datetime.now(UTC)
    job = make_job(
        source_board_id=candidate["source_board_id"], source_job_id=candidate["source_job_id"],
        apply_url=candidate["apply_url"], posted_at=now, description_text=description,
        eligible_countries=countries,
    )
    original = None if age is None else proof(job, now - timedelta(hours=age), now)
    assert delivery_posting_freshness_disposition(
        job=job, proof=original, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) == age_hold
    brief = load_search_brief(STRICT_US_PATH)
    brief.work_mode.reject_recurring_in_person_attendance = True
    assert match_job(job, brief).decision is decision


def test_fixed_transport_has_host_verification_no_proxies_and_zero_retries(monkeypatch):
    options = {}

    def constructor(**kwargs):
        options.update(kwargs)
        return object()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", constructor)
    automatic._make_transport()
    assert options == {"verify": True, "retries": 0, "trust_env": False}


def employer_approval(**changes):
    now = datetime.now(UTC)
    row = {
        "schema": "greenhouse-employer-automatic-review-v1",
        "approved_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=1)).isoformat(),
        "employer_host": EMPLOYER,
        "employer_path": "/job",
        "owner_ip": "93.184.216.34",
        "board": BOARD,
        "application_host": "job-boards.greenhouse.io",
        "application_ip": "1.1.1.1",
    } | changes
    raw = json.dumps(row).encode()
    return raw, sha256(raw).hexdigest()


def run_under_employer(job_id, approval):
    return asyncio.run(automatic.check_employer_job_for_review(*approval, job_id))


def test_one_employer_approval_checks_two_postings_without_per_job_approval(wire):
    approval = employer_approval()
    second_id = JOB_ID + 1
    attempts = wire(
        html(OWNER_HTML), html(FORM_HTML),
        html(OWNER_HTML.replace(str(JOB_ID).encode(), str(second_id).encode())), html(FORM_HTML),
    )
    first = run_under_employer(str(JOB_ID), approval)
    second = run_under_employer(str(second_id), approval)
    assert len(attempts) == 4  # At most two requests for each explicit posting check.
    assert first["approved_route_sha256"] == second["approved_route_sha256"] == approval[1]
    assert first["source_job_id"] == str(JOB_ID) and second["source_job_id"] == str(second_id)
    assert first["apply_url"] == FORM and second["apply_url"] == FORM.replace(
        str(JOB_ID), str(second_id),
    )
    assert all("eligible" not in row and "posted_at" not in row for row in (first, second))
    assert attempts[2].url.raw_path == f"/job?gh_jid={second_id}".encode()


@pytest.mark.parametrize(("job_id", "change"), [
    (OWNER, {}),
    ("8e7", {}),
    (" 8477852", {}),
    ("08477852", {}),
    (str(JOB_ID), {"employer_path": "/role/../job"}),
    (str(JOB_ID), {"employer_path": "/role%2fjob"}),
    (str(JOB_ID), {"employer_host": EMPLOYER + "/job"}),
    (str(JOB_ID), {"expires_at": "2025-12-15T00:00:00+00:00"}),
    (str(JOB_ID), {"application_host": "unrelated.example"}),
])
def test_employer_approval_rejects_unrelated_inputs_before_egress(wire, job_id, change):
    attempts = wire()
    with pytest.raises(ValueError):
        run_under_employer(job_id, employer_approval(**change))
    assert not attempts


@pytest.mark.parametrize("owner_body", [
    OWNER_HTML.replace(BOARD.encode(), b"wrong"),
    OWNER_HTML.replace(str(JOB_ID).encode(), b"1"),
    OWNER_HTML.replace(b"/embed/job_app", b"/embed/different"),
    OWNER_HTML.replace(b"boards.greenhouse.io", b"other.example"),
    OWNER_HTML.replace(b"<iframe ", b"<iframe srcdoc='other document' "),
    OWNER_HTML + OWNER_HTML,
    b"<p>Employer posting moved.</p>",
])
def test_employer_route_rechecks_live_embed_evidence_before_the_form(wire, owner_body):
    attempts = wire(html(owner_body))
    with pytest.raises(ValueError):
        run_under_employer(str(JOB_ID), employer_approval())
    assert len(attempts) == 1


def test_employer_id_cli_uses_review_only_and_is_exclusive(wire, monkeypatch, capsys):
    attempts = wire(html(OWNER_HTML), html(FORM_HTML))
    raw, pin = employer_approval()
    monkeypatch.setattr(automatic.manual, "_read_private_file", lambda _path: raw)
    argv = [
        "automatic", "--review-only", "--approved-route", "private.json",
        "--approved-sha256", pin, "--job-id", str(JOB_ID),
    ]
    monkeypatch.setattr("sys.argv", argv)
    assert automatic.main() == 0
    assert json.loads(capsys.readouterr().out)["apply_url"] == FORM
    assert len(attempts) == 2

    monkeypatch.setattr("sys.argv", [*argv, "--submitted-url", OWNER])
    with pytest.raises(SystemExit):
        automatic.main()
    assert not capsys.readouterr().out and len(attempts) == 2


def test_bound_employer_application_block_is_not_retried(wire):
    attempts = wire(html(OWNER_HTML), html(b"blocked", status=403))
    with pytest.raises(ValueError, match="did not return complete plain HTML"):
        run_under_employer(str(JOB_ID), employer_approval())
    assert len(attempts) == 2
