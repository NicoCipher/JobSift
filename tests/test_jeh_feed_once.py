"""One explicit private engineering-feed observation, synthetic transport only."""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

import httpx
import pytest

from validation.protected_index_fixture_contract import jeh_feed_once as feed

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
CANARY = "SYNTHETIC-private-canary"
SLUG = "synthetic-engineering-123"
PAGE = f"https://jobseveryhour.com/job/{SLUG}/"


def claim_dir(tmp_path, **changes):
    tmp_path.chmod(0o700)
    value = {
        "version": "jeh-one-shot-feed-v1", "feed": feed.FEED,
        "claim_id": str(uuid4()), "issued_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(minutes=5)).isoformat(), **changes,
    }
    path = tmp_path / feed.CLAIM_FILE
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return tmp_path


def row(slug=SLUG, url=PAGE, **kwargs):
    return {"id": slug, "url": url, "title": CANARY, "description": CANARY, **kwargs}


def run_fixture(path, handler, *, now=NOW, enabled=True):
    calls = []
    def wrapped(request):
        calls.append(request)
        assert request.method == "GET" and str(request.url) == feed.FEED
        assert not request.url.query and not request.content
        assert set(request.headers) == {"host", "accept", "accept-encoding"}
        assert request.headers["accept"] == "application/json" and request.headers["accept-encoding"] == "identity"
        assert (path / feed.CONSUMED_FILE).read_bytes() == b"consumed\n"
        return handler(request)

    result = feed.run_fixture(httpx.MockTransport(wrapped), claim_dir=path, now=now, enabled=enabled)
    assert len(calls) == result["index_requests"] <= 1
    assert result["employer_requests"] == result["mcp_requests"] == 0
    assert not result["delivery_authorized"] and not result["shared_production_quota_proven"]
    assert result["record_cap"] is None
    assert CANARY not in json.dumps(result) and PAGE not in json.dumps(result)
    return result, calls


def test_one_exact_private_pair_retained_without_other_job_data(tmp_path):
    path = claim_dir(tmp_path)
    rows = [
        None, row("conflict", "https://jobseveryhour.com/job/conflict/"),
        row("conflict", "https://wrong.invalid/private"),
        row("wrong", PAGE), row(5, PAGE), row(),
        row("another", "https://jobseveryhour.com/job/another/"),
    ]
    result, calls = run_fixture(path, lambda _: httpx.Response(200, json={"jobs": rows}))
    assert len(calls) == 1 and result["status"] == "canonical_listing_retained"
    assert result["raw_records"] == len(rows) and result["raw_count_confirmed"]
    assert result["canonical_pairs"] == 2 and result["retained_count"] == 1
    assert result["partial_shape_counts"]["object"] == len(rows)-1
    retained = path / feed.RETAINED_FILE
    assert stat.S_IMODE(retained.stat().st_mode) == 0o600
    assert retained.stat().st_nlink == 1
    assert json.loads(retained.read_text()) == {"job_id": SLUG, "page_url": PAGE, "feed": feed.FEED}
    assert CANARY not in retained.read_text() and "another" not in retained.read_text()
    result, calls = run_fixture(path, lambda _: pytest.fail("replayed claim"), now=NOW+timedelta(minutes=2))
    assert not calls and result["held_reason"] == "claim_consumed"
    assert json.loads(retained.read_text())["job_id"] == SLUG


@pytest.mark.parametrize("body,expected_count,status", [
    ({"jobs": []}, 0, "no_canonical_listing"),
    ({"jobs": [{"id": SLUG, "url": PAGE+"?x=1"}, None]}, 2, "no_canonical_listing"),
    ({"jobs": [row("id", PAGE), row("UPPER", "https://jobseveryhour.com/job/UPPER/")]}, 2, "no_canonical_listing"),
    ({"jobs": [row(SLUG, PAGE), row(SLUG, None)]}, 2, "no_canonical_listing"),
    ({"jobs": "unknown"}, None, "contract_held"),
    ({"data": {"jobs": [row()]}}, None, "contract_held"),
])
def test_no_synthetic_identity_or_unconfirmed_count(tmp_path, body, expected_count, status):
    path = claim_dir(tmp_path)
    result, calls = run_fixture(path, lambda _: httpx.Response(200, json=body))
    assert len(calls) == 1 and result["status"] == status
    assert result["raw_records"] == expected_count
    assert result["raw_count_confirmed"] == (expected_count is not None)
    assert result["retained_count"] == 0 and not (path / feed.RETAINED_FILE).exists()


@pytest.mark.parametrize("status", [304, 401, 403, 429, 302, 503])
def test_response_held_never_retry_or_redirect(tmp_path, status):
    path = claim_dir(tmp_path)
    result, calls = run_fixture(path, lambda _: httpx.Response(status, headers={"Location": "https://private.invalid"}))
    assert len(calls) == 1 and result["http_status"] == status
    assert not result["raw_count_confirmed"] and result["retained_count"] == 0
    assert result["status"] == ("rate_limited" if status == 429 else "response_held")
    second, calls = run_fixture(path, lambda _: pytest.fail("replayed held attempt"), now=NOW)
    assert not calls and second["held_reason"] == "claim_consumed"


@pytest.mark.parametrize("response,reason", [
    (httpx.Response(200, json={"jobs": [row()]}, headers={"Set-Cookie": CANARY}), "response_cookie"),
    (httpx.Response(200, json={}, headers={"Content-Range": CANARY}), "response_range"),
    (httpx.Response(200, stream=httpx.ByteStream(b"raw"), headers={"Content-Encoding": "gzip", "Content-Type": "application/json"}), "response_encoding"),
    (httpx.Response(200, text=CANARY), "response_media"),
    (httpx.Response(200, json={}, headers={"Content-Length": "99"}), "response_length"),
    (httpx.Response(200, json={}, headers={"Content-Length": str(feed.MAX_RESPONSE_BYTES+1)}), "response_limit"),
    (httpx.Response(200, content=b'{"jobs":[],"jobs":[]}', headers={"Content-Type": "application/json"}), "duplicate_json"),
    (httpx.Response(200, content=CANARY.encode(), headers={"Content-Type": "application/json"}), "invalid_json"),
])
def test_bounded_static_response_failures(tmp_path, response, reason):
    path = claim_dir(tmp_path)
    result, calls = run_fixture(path, lambda _: response)
    assert len(calls) == 1 and result["held_reason"] == reason
    assert not result["raw_count_confirmed"] and not (path / feed.RETAINED_FILE).exists()
    assert response.is_closed


def test_oversized_stream_closes_without_retention(tmp_path):
    class Oversized(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            for _ in range(feed.MAX_RESPONSE_BYTES//8192+2):
                yield b"x"*8192

        def close(self):
            self.closed = True

    stream = Oversized()
    path = claim_dir(tmp_path)
    result, calls = run_fixture(path, lambda _: httpx.Response(
        200, headers={"Content-Type": "application/json"}, stream=stream,
    ))
    assert len(calls) == 1 and stream.closed and result["held_reason"] == "response_limit"
    assert not (path / feed.RETAINED_FILE).exists()


def test_uncertain_attempt_consumed_before_driver_and_never_retried(tmp_path):
    path = claim_dir(tmp_path)
    def fail(request):
        raise httpx.ReadTimeout(CANARY, request=request)
    result, calls = run_fixture(path, fail)
    assert len(calls) == 1 and result["held_reason"] == "transport_timeout"
    assert not result["raw_count_confirmed"]
    assert (path / feed.CONSUMED_FILE).exists()
    second, calls = run_fixture(path, lambda _: pytest.fail("retry after timeout"))
    assert not calls and second["held_reason"] == "claim_consumed"


@pytest.mark.parametrize("changes", [
    {"feed": "https://foreign.invalid/private"}, {"version": "wrong"},
    {"claim_id": "private"}, {"expires_at": NOW.isoformat()},
    {"issued_at": (NOW+timedelta(seconds=1)).isoformat()},
    {"expires_at": (NOW+timedelta(minutes=16)).isoformat()}, {"extra": CANARY},
])
def test_wrong_or_expired_claim_holds_before_transport(tmp_path, changes):
    path = claim_dir(tmp_path, **changes)
    result, calls = run_fixture(path, lambda _: pytest.fail("invalid claim sent"))
    assert not calls and result["held_reason"] == "claim_held"
    assert not (path / feed.CONSUMED_FILE).exists()


@pytest.mark.parametrize("case", ["directory_mode", "claim_mode", "claim_symlink", "claim_hardlink",
                                  "duplicate", "prior_retained", "prior_consumed", "missing"])
def test_private_claim_directory_and_file_integrity(tmp_path, case):
    path = claim_dir(tmp_path)
    claim = path / feed.CLAIM_FILE
    if case == "directory_mode":
        path.chmod(0o755)
    elif case == "claim_mode":
        claim.chmod(0o644)
    elif case == "claim_symlink":
        copy = path / "copy"
        claim.rename(copy)
        claim.symlink_to(copy)
    elif case == "claim_hardlink":
        os.link(claim, path / "copy")
    elif case == "duplicate":
        claim.write_text('{"version":"jeh-one-shot-feed-v1","version":"jeh-one-shot-feed-v1"}')
    elif case == "prior_retained":
        (path / feed.RETAINED_FILE).write_text("existing")
    elif case == "prior_consumed":
        (path / feed.CONSUMED_FILE).write_text("existing")
    elif case == "missing":
        claim.unlink()
    result, calls = run_fixture(path, lambda _: pytest.fail("invalid local state sent"))
    assert not calls
    assert result["held_reason"] == ("claim_consumed" if case in {"prior_retained", "prior_consumed"} else "claim_held")


def test_disabled_fixture_and_nonmock_transport_hold_before_claim(tmp_path):
    path = claim_dir(tmp_path)
    result, calls = run_fixture(path, lambda _: pytest.fail("disabled"), enabled=1)
    assert not calls and result["held_reason"] == "authority_unavailable"
    assert feed.run_fixture(object(), claim_dir=path, now=NOW, enabled=True)["held_reason"] == "authority_unavailable"
    assert not (path / feed.CONSUMED_FILE).exists()


def test_direct_default_or_nonsterile_never_construct_driver(tmp_path, monkeypatch, capsys):
    path = claim_dir(tmp_path)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: pytest.fail("real constructor"))
    assert feed.main(["--claim-dir", str(path)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["held_reason"] == "authority_unavailable" and result["index_requests"] == 0
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", CANARY)
    assert feed.main(["--claim-dir", str(path), "--execute-direct-one-shot"]) == 2
    assert "CANARY" not in capsys.readouterr().out
    assert not (path / feed.CONSUMED_FILE).exists()


def test_exact_direct_branch_under_synthetic_sterile_environment_consumes_before_constructor(tmp_path, monkeypatch, capsys):
    path = claim_dir(tmp_path, issued_at=(datetime.now(UTC)-timedelta(seconds=1)).isoformat(),
                     expires_at=(datetime.now(UTC)+timedelta(minutes=5)).isoformat())
    # Synthetic-only constructor. No network even when the local carrier flag is set.
    monkeypatch.setattr(feed.os, "environ", dict(feed._STERILE_ENV))
    calls = []
    def driver(**kwargs):
        assert (path / feed.CONSUMED_FILE).exists() and kwargs["retries"] == 0
        assert kwargs["trust_env"] is False and kwargs["verify"] is True
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"jobs": [row()]})
        return httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "HTTPTransport", driver)
    args = ["--claim-dir", str(path), "--execute-direct-one-shot"]
    assert feed.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["index_requests"] == len(calls) == 1
    assert result["retained_count"] == 1 and PAGE not in str(result)
    assert feed.main(args) == 3
    assert json.loads(capsys.readouterr().out)["held_reason"] == "claim_consumed"
    assert len(calls) == 1



def test_concurrent_claim_consumption_allows_only_one_local_attempt(tmp_path):
    path = claim_dir(tmp_path)
    counter = []
    lock = Lock()

    def handler(_):
        with lock:
            counter.append(1)
        return httpx.Response(200, json={"jobs": [row()]})

    def run(_):
        return feed.run_fixture(httpx.MockTransport(handler), claim_dir=path, now=NOW, enabled=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, range(2)))
    assert len(counter) == sum(result["index_requests"] for result in results) == 1
    assert sorted(result["retained_count"] for result in results) == [0, 1]
    assert (path / feed.RETAINED_FILE).is_file()


def test_confirmed_count_retained_if_successful_read_transport_cleanup_fails(tmp_path):
    # Existing fixture gate accepts exact MockTransport, so fail close through
    # the synthetic exact instance, not a widened subclass.
    path = claim_dir(tmp_path)
    inner = httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": [row(), None]}))
    def close():
        raise RuntimeError(CANARY)
    inner.close = close
    result = feed.run_fixture(inner, claim_dir=path, now=NOW, enabled=True)
    assert result["index_requests"] == 1 and result["raw_records"] == 2
    assert result["raw_count_confirmed"] and result["status"] == "response_held"
    assert result["retained_count"] == 0 and not (path / feed.RETAINED_FILE).exists()
    assert CANARY not in json.dumps(result)
