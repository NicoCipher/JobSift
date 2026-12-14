import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest

from validation.reviewed_greenhouse_manifest_v1.manifest import validate_reviewed_manifest

NOW = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
AGE = timedelta(hours=48)
CAPTURED = NOW - timedelta(minutes=30)


def digest(body):
    return sha256(body).hexdigest()


def snapshot(url, body, captures, at=CAPTURED):
    captures[digest(body)] = body
    content_type = "application/json" if url.startswith("https://boards-api.") else "text/html"
    return {
        "url": url, "status": 200, "content_type": content_type,
        "captured_at": at.isoformat(), "sha256": digest(body),
    }


def packet(count=1):
    captures = {}
    rows = []
    for idx in range(1, count + 1):
        board = f"Example-{idx}"
        owner = f"hiring-{idx}.example"
        root = f"https://job-boards.greenhouse.io/{board}"
        page = f"https://{owner}/careers"
        html = f'<a href="{root}">Open roles</a>'.encode()
        jobs = json.dumps({"jobs": [{"id": idx, "absolute_url": f"{root}/jobs/{idx}"}]}).encode()
        rows.append({
            "root_url": root, "owner_host": owner, "witness_id": idx,
            "owner_page": snapshot(page, html, captures),
            "feed": snapshot(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", jobs, captures),
        })
    return {"schema": "reviewed-greenhouse-manifest-v1", "reviewed_at": NOW.isoformat(), "boards": rows}, captures


def review(data, captures, *, expected=None, existing=frozenset(), now=NOW):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return validate_reviewed_manifest(
        raw, approved_manifest_sha256=digest(raw) if expected is None else expected,
        captures=captures, existing_identities=existing, now=now,
    )


def test_accepts_six_synthetic_direct_links_as_immutable_evidence_only():
    manifest, captures = packet(6)
    result = review(manifest, captures)
    assert len(result.boards) == 6
    assert result.boards[0].identity == "greenhouse:Example-1"
    assert result.boards[0].witness_id == 1
    assert result.valid_until == CAPTURED + AGE
    assert result.manifest_sha256 == digest(json.dumps(manifest).encode())
    assert not hasattr(result, "budget")
    assert not hasattr(result, "admitted")
    assert not hasattr(result, "probed")
    assert not hasattr(result, "queue")
    with pytest.raises(FrozenInstanceError):
        result.boards[0].identity = "other"


def test_requires_independent_exact_byte_pin_and_original_complete_captures():
    manifest, captures = packet()
    raw = json.dumps(manifest).encode()
    pin = digest(raw)
    with pytest.raises(ValueError, match="approval"):
        review(raw + b" ", captures, expected=pin)
    with pytest.raises(ValueError, match="approval"):
        validate_reviewed_manifest(
            raw, approved_manifest_sha256=None, captures=captures,
            existing_identities=frozenset(), now=NOW,
        )
    with pytest.raises(ValueError, match="capture"):
        review(raw, {}, expected=pin)
    hashes = dict(captures)
    key = manifest["boards"][0]["owner_page"]["sha256"]
    hashes[key] = b"<a href='https://job-boards.greenhouse.io/Example-1'>Changed</a>"
    with pytest.raises(ValueError, match="capture"):
        review(raw, hashes, expected=pin)


@pytest.mark.parametrize("href", [
    "https://job-boards.eu.greenhouse.io/Example-1",
    "https://job-boards.greenhouse.io/example-1",
    "https://job-boards.greenhouse.io/Example-1/jobs/1",
    "https://job-boards.greenhouse.io/Other",
    "https://job-boards.greenhouse.io/Example-1?gh_src=123",
])
def test_requires_observed_owner_anchor_to_exact_global_route(href):
    manifest, captures = packet()
    row = manifest["boards"][0]
    raw = f'<a href="{href}">Open roles</a>'.encode()
    row["owner_page"] = snapshot(row["owner_page"]["url"], raw, captures)
    with pytest.raises(ValueError, match="direct owner"):
        review(manifest, captures)


@pytest.mark.parametrize("template", [
    '<script>var evidence = "<a href=\"{root}\">example</a>";</script>',
    '<!-- <a href="{root}">removed</a> -->',
    '<template><a href="{root}">not published</a></template>',
    '<a href="{root}" hidden>not displayed</a>',
    '<div hidden><a href="{root}">not displayed</a></div>',
    '<div style="font-size: 12px; display: none !important"><a href="{root}">inactive</a></div>',
    '<textarea><a href="{root}">example markup only</a></textarea>',
    '<a href="https://hiring-1.example/jobs?gh_jid=1">same ID</a>',
    '<a href="https://job-boards.greenhouse.io/Example-1/jobs/1">witness only</a>',
])
def test_no_owner_link_inference_from_inert_markup_or_job_witness(template):
    manifest, captures = packet()
    row = manifest["boards"][0]
    html = template.format(root=row["root_url"]).encode()
    row["owner_page"] = snapshot(row["owner_page"]["url"], html, captures)
    with pytest.raises(ValueError, match="direct owner"):
        review(manifest, captures)


@pytest.mark.parametrize(("field", "value"), [
    ("root_url", "https://job-boards.eu.greenhouse.io/Example-1"),
    ("root_url", "https://job-boards.greenhouse.io:443/Example-1"),
    ("owner_host", "www.hiring-1.example"),
    ("owner_host", "job-boards.greenhouse.io"),
    ("witness_id", True),
    ("witness_id", 2),
    ("admitted", True),
    ("budget", 15),
])
def test_rejects_wrong_authority_witness_and_claims(field, value):
    manifest, captures = packet()
    manifest["boards"][0][field] = value
    with pytest.raises(ValueError):
        review(manifest, captures)


@pytest.mark.parametrize(("field", "value"), [
    ("url", "https://boards-api.eu.greenhouse.io/v1/boards/Example-1/jobs"),
    ("url", "https://boards-api.greenhouse.io/v1/boards/example-1/jobs"),
    ("status", 429),
    ("status", 403),
    ("content_type", "text/html"),
])
def test_requires_exact_official_successful_global_feed_capture(field, value):
    manifest, captures = packet()
    manifest["boards"][0]["feed"][field] = value
    with pytest.raises(ValueError, match="feed"):
        review(manifest, captures)


@pytest.mark.parametrize("jobs", [
    [],
    [{"id": 2, "absolute_url": "https://job-boards.greenhouse.io/Example-1/jobs/1"}],
    [{"id": 1, "absolute_url": "https://job-boards.eu.greenhouse.io/Example-1/jobs/1"}],
    [{"id": 1, "absolute_url": "https://job-boards.greenhouse.io/Other/jobs/1"}],
    [{"id": 1, "absolute_url": "https://hiring-1.example/jobs?gh_jid=1"}],
    [{"id": 1, "absolute_url": "https://job-boards.greenhouse.io/Example-1/jobs/2"}],
    [{"id": 1}, {"id": 1, "absolute_url": "https://job-boards.greenhouse.io/Example-1/jobs/1"}],
])
def test_requires_unique_exact_board_token_and_id_in_vendor_witness(jobs):
    manifest, captures = packet()
    row = manifest["boards"][0]
    row["feed"] = snapshot(row["feed"]["url"], json.dumps({"jobs": jobs}).encode(), captures)
    with pytest.raises(ValueError, match="witness"):
        review(manifest, captures)


def test_rejects_replay_and_case_aliases_against_current_supplied_sets():
    manifest, captures = packet()
    for present in ("greenhouse:Example-1", "greenhouse:EXAMPLE-1"):
        with pytest.raises(ValueError, match="known or repeated"):
            review(manifest, captures, existing={present})
    manifest["boards"] *= 2
    with pytest.raises(ValueError, match="known or repeated"):
        review(manifest, captures)


def test_expires_on_earliest_evidence_and_does_not_extend_by_reapproval():
    manifest, captures = packet()
    assert review(manifest, captures, now=CAPTURED + AGE - timedelta(microseconds=1))
    with pytest.raises(ValueError, match="expir"):
        review(manifest, captures, now=CAPTURED + AGE)
    manifest["reviewed_at"] = (CAPTURED + AGE).isoformat()
    with pytest.raises(ValueError, match="expir"):
        review(manifest, captures, now=CAPTURED + AGE)


def test_compares_distinct_fold_instants_and_rejects_naive_times():
    manifest, captures = packet()
    early = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=0)
    with pytest.raises(ValueError, match="review"):
        review(manifest, captures, now=early)
    manifest["reviewed_at"] = "2026-11-01T06:30"
    with pytest.raises(ValueError, match="review"):
        review(manifest, captures)


def test_rejects_reconstructed_json_with_duplicated_keys():
    manifest, captures = packet()
    raw = json.dumps(manifest).replace('"witness_id": 1', '"witness_id": 9, "witness_id": 1').encode()
    with pytest.raises(ValueError, match="duplicate"):
        review(raw, captures)
