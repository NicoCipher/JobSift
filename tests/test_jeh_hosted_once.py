"""Real retained-feed fixture through hosted wrapper, no external calls."""
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from validation.protected_index_fixture_contract import jeh_feed_once as feed
from validation.protected_index_fixture_contract import jeh_hosted_once as hosted
from validation.protected_index_fixture_contract import jeh_private_listing as codec

SLUG = "private-synthetic-engineering"
PAGE = f"https://jobseveryhour.com/job/{SLUG}/"


def environment(tmp_path, key):
    return {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_ID": "1356268330",
        "GITHUB_REF": codec.BRANCH, "GITHUB_WORKFLOW_REF": hosted.WORKFLOW,
        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "b"*40, "GITHUB_WORKFLOW_SHA": "b"*40,
        "EXPECTED_SHA": "b"*40, "GITHUB_RUN_ID": "123",
        "PRIVATE_RECIPIENT": recipient_public_key(key), "RUNNER_TEMP": str(tmp_path),
    }


def mocked_child(rows, calls):
    def child(directory):
        def transport(request):
            calls.append(request)
            assert request.method == "GET" and str(request.url) == feed.FEED
            return httpx.Response(200, json={"jobs": rows})
        result = feed.run_fixture(httpx.MockTransport(transport), claim_dir=directory,
                                  now=datetime.now(UTC), enabled=True)
        return SimpleNamespace(stdout=json.dumps(result).encode("ascii"),
                               returncode=0 if result["status"] == "canonical_listing_retained" else 3)
    return child


def test_hosted_exact_one_get_and_ciphertext_only(tmp_path):
    key = generate_recipient_key()
    env = environment(tmp_path, key)
    calls = []
    report, rc = hosted._execute(env, mocked_child([
        {"id": SLUG, "url": PAGE, "title": "raw-private-canary"},
        {"id": "second", "url": "https://jobseveryhour.com/job/second/"},
    ], calls), mode="fixture_only")
    assert rc == 0 and len(calls) == report["index_requests"] == 1
    assert report["raw_records"] == report["canonical_pairs"] == 2
    assert report["record_cap"] is None
    assert report["mcp_requests"] == report["employer_requests"] == 0
    assert report["encrypted_artifact_ready"] is True
    assert list(tmp_path.iterdir()) == [tmp_path / codec.ARTIFACT]
    envelope = (tmp_path / codec.ARTIFACT).read_bytes()
    assert SLUG.encode() not in envelope and b"raw-private-canary" not in envelope
    assert SLUG not in json.dumps(report) and "raw-private-canary" not in json.dumps(report)
    context, _ = hosted.preflight(env)
    pin = codec.IndependentProducerPin(context, codec.ARTIFACT, hashlib.sha256(envelope).hexdigest())
    assert codec.open_listing(key, envelope, independently_authenticated_pin=pin) == codec.RetainedListing(SLUG, PAGE)
    with pytest.raises(ValueError):
        hosted._execute(env, lambda _: pytest.fail("repeated output"), mode="fixture_only")


@pytest.mark.parametrize("name,value", [
    ("GITHUB_ACTIONS", "false"), ("GITHUB_EVENT_NAME", "push"),
    ("GITHUB_REPOSITORY", "Other/Repo"), ("GITHUB_REPOSITORY_ID", "1"),
    ("GITHUB_REF", "refs/heads/main"), ("GITHUB_WORKFLOW_REF", "wrong"),
    ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_SHA", "c"*40),
    ("GITHUB_WORKFLOW_SHA", "c"*40), ("EXPECTED_SHA", "0"*40), ("GITHUB_RUN_ID", "abc"),
    ("PRIVATE_RECIPIENT", "invalid"), ("DATABASE_URL", "private"),
    ("JOBSIFT_PERSISTENCE_BACKEND", "postgres"), ("HTTPS_PROXY", "private"),
])
def test_wrong_host_scope_or_credentials_never_child(tmp_path, name, value):
    env = environment(tmp_path, generate_recipient_key())
    env[name] = value
    with pytest.raises(ValueError):
        hosted._execute(env, lambda _: pytest.fail("unapproved child"), mode="fixture_only")
    assert not list(tmp_path.iterdir())


def test_empty_or_noncanonical_feed_no_artifact(tmp_path):
    key = generate_recipient_key()
    calls = []
    report, rc = hosted._execute(environment(tmp_path, key),
                                 mocked_child([{"id": SLUG, "url": PAGE+"?x=1"}], calls),
                                 mode="fixture_only")
    assert rc == 3 and len(calls) == report["index_requests"] == report["raw_records"] == 1
    assert report["retained_count"] == 0 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("changes", [
    {"status": "raw-private-canary"}, {"index_requests": True}, {"index_requests": 2},
    {"raw_records": -1}, {"raw_count_confirmed": False}, {"canonical_pairs": 2},
    {"retained_count": 0}, {"record_cap": 50}, {"mcp_requests": 1}, {"employer_requests": False},
    {"delivery_authorized": True}, {"shared_production_quota_proven": True},
])
def test_incoherent_child_aggregates_hold(changes):
    report = feed._report("fixture_only", "canonical_listing_retained", attempts=1,
                          raw=1, canonical=1, retained=1)
    report.update(changes)
    with pytest.raises(ValueError):
        hosted.aggregate_report(json.dumps(report).encode(), 0, mode="fixture_only")


def test_untrusted_extra_child_fields_never_emitted():
    report = feed._report("fixture_only", "canonical_listing_retained", attempts=1,
                          raw=1, canonical=1, retained=1)
    report["untrusted"] = SLUG
    report["partial_shape_counts"] = {SLUG: PAGE}
    aggregate = hosted.aggregate_report(json.dumps(report).encode(), 0, mode="fixture_only")
    assert SLUG not in json.dumps(aggregate) and PAGE not in json.dumps(aggregate)


def test_workflow_is_manual_branch_only_and_ciphertext_only():
    path = Path(".github/workflows/review-source-search.yml")
    yaml = path.read_text()
    assert "workflow_dispatch:" in yaml and "schedule:" not in yaml and "push:" not in yaml
    assert "default: false" in yaml and 'GITHUB_RUN_ATTEMPT" != "1"' in yaml
    assert codec.BRANCH in yaml and "persist-credentials: false" in yaml
    assert "validation.protected_index_fixture_contract.jeh_hosted_once" in yaml
    assert yaml.count("actions/upload-artifact@v4") == 1
    assert "runner.temp }}/jeh-private-retained-listing.enc" in yaml
    assert "if-no-files-found: error" in yaml and "retention-days: 1" in yaml
    assert "secrets." not in yaml and "NEON" not in yaml and "SHEET" not in yaml


def test_confirmed_raw_count_survives_encryption_failure(tmp_path, monkeypatch):
    key = generate_recipient_key()
    calls = []

    def no_seal(*args, **kwargs):
        raise ValueError("raw-private-canary")

    monkeypatch.setattr(codec, "seal_listing", no_seal)
    report, rc = hosted._execute(environment(tmp_path, key),
                                 mocked_child([{"id": SLUG, "url": PAGE}], calls),
                                 mode="fixture_only")
    assert rc == 3 and len(calls) == report["index_requests"] == report["raw_records"] == 1
    assert report["status"] == "encrypted_retention_held"
    assert report["encrypted_artifact_ready"] is False and not list(tmp_path.iterdir())
    assert "raw-private-canary" not in json.dumps(report)
