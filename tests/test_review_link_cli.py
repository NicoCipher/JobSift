import json
import socket
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import escape

import httpx
import pytest

from job_scout import cli
from validation.reviewed_greenhouse_manifest_v1 import automatic

JOB = "8477999"
OWNER = "www.instacart.careers"
APPLICATION = "job-boards.greenhouse.io"
FORM = f"https://{APPLICATION}/embed/job_app?for=instacart&token={JOB}"


def policy(**changes):
    now = datetime.now(UTC)
    return {
        "schema": "greenhouse-employer-automatic-review-v1",
        "approved_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "employer_host": OWNER,
        "employer_path": "/job",
        "owner_ip": "93.184.216.34",
        "board": "instacart",
        "application_host": APPLICATION,
        "application_ip": "1.1.1.1",
    } | changes


@pytest.fixture
def wire(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("private link review must not access live network or a database")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(cli, "create_repository", forbidden)
    monkeypatch.setattr(cli, "SQLiteRepository", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)

    def configure(*, bad_owner=False, form_status=200):
        calls = []

        async def handle(request):
            calls.append(request)
            assert request.method == "GET"
            assert "authorization" not in request.headers and "cookie" not in request.headers
            if len(calls) == 1:
                embed = FORM if not bad_owner else FORM.replace("for=instacart", "for=another")
                document = f'<iframe src="{escape(embed)}"></iframe>'.encode()
                status = 200
            else:
                assert len(calls) == 2
                document = b'<form><button type="submit">Submit application</button></form>'
                status = form_status
            return httpx.Response(
                status,
                headers={"Content-Type": "text/html", "Content-Length": str(len(document))},
                stream=Body(document),
            )

        monkeypatch.setattr(automatic, "_make_transport", lambda: httpx.MockTransport(handle))
        return calls

    return configure


class Body(httpx.AsyncByteStream):
    def __init__(self, raw):
        self.raw = raw

    async def __aiter__(self):
        yield self.raw


def args_for(tmp_path, packet, job=JOB):
    raw = json.dumps(packet).encode()
    file = tmp_path / "private-policy.json"
    file.write_bytes(raw)
    return [
        "job-scout", "review-link", "--review-only", "--job-id", job,
        "--approved-policy", str(file), "--approved-sha256", sha256(raw).hexdigest(),
    ]


def test_existing_operator_command_returns_only_private_candidate(
    wire, tmp_path, capsys, monkeypatch,
):
    calls = wire()
    monkeypatch.setattr(sys, "argv", args_for(tmp_path, policy()))
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "status": "review_candidate", "source": "greenhouse", "review_key": f"greenhouse:instacart:{JOB}",
        "apply_url": FORM, "duplicate_check": "not_checked",
    }
    assert [c.headers["host"] for c in calls] == [OWNER, APPLICATION]
    assert [c.url.raw_path for c in calls] == [
        f"/job?gh_jid={JOB}".encode(), f"/embed/job_app?for=instacart&token={JOB}".encode(),
    ]


@pytest.mark.parametrize("problem", [
    "no_opt_in", "no_pin", "wrong_pin", "not_numeric", "approved_other_board",
    "approved_other_employer", "approved_other_path", "too_long", "expired", "bad_address",
])
def test_operator_does_not_check_without_exact_current_approval(
    problem, wire, tmp_path, capsys, monkeypatch,
):
    calls = wire()
    now = datetime.now(UTC)
    changes = {
        "approved_other_board": {"board": "another"},
        "approved_other_employer": {"employer_host": "other.example"},
        "approved_other_path": {"employer_path": "/other"},
        "too_long": {"expires_at": (now + timedelta(hours=1)).isoformat()},
        "expired": {"expires_at": (now - timedelta(seconds=2)).isoformat()},
        "bad_address": {"owner_ip": "127.0.0.1"},
    }
    args = args_for(tmp_path, policy(**changes.get(problem, {})), (
        FORM if problem == "not_numeric" else JOB
    ))
    if problem == "no_opt_in":
        args.remove("--review-only")
    elif problem == "no_pin":
        args = args[:-2]
    elif problem == "wrong_pin":
        args[-1] = "0" * 64
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code == 2
    assert not calls and capsys.readouterr().out == ""


@pytest.mark.parametrize(("bad_owner", "form_status", "tries"), [(True, 200, 1), (False, 403, 2)])
def test_operator_holds_without_retry_when_official_evidence_is_wrong_or_blocked(
    bad_owner, form_status, tries, tmp_path, capsys, monkeypatch, wire,
):
    calls = wire(bad_owner=bad_owner, form_status=form_status)
    monkeypatch.setattr(sys, "argv", args_for(tmp_path, policy()))
    with pytest.raises(SystemExit) as failure:
        cli.main()
    seen = capsys.readouterr()
    assert failure.value.code == 2 and len(calls) == tries
    assert seen.out == "" and "official pages could not be verified" in seen.err
