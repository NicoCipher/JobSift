"""Owner-gated, one-time genesis for the isolated encrypted index journal.

Only GitHub metadata and Git objects are permitted. No source, Neon, Sheets,
or scheduler operation. An owner-reviewed reconciled counter snapshot must
already exist; this program never infers an empty or zero starting ledger.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from job_scout.neon_github_journal_transport import (
    _bad_constant,
    _canonical,
    _git_sha,
    _object,
    _unique,
)
from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_counter_snapshot import (
    MAX_COUNTER_CHECKPOINT_BYTES,
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_github_fixture import (
    APP_ID,
    INSTALLATION_ID,
    OWNER_ID,
    STATE_PATH,
    _tree_sha,
)
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    _sha,
)
from job_scout.storage.shared_index_quota import _decode

_API = "https://api.github.com"
_SOURCE_REPO = "NicoCipher/JobSift"
_SOURCE_REPO_ID = "1356268330"
_WORKFLOW = ".github/workflows/index-journal-genesis.yml"
_JOURNAL_PATH = "/repos/" + REPOSITORY_NAME
_REF_PATH = "/git/ref/" + JOURNAL_REF.removeprefix("refs/")
_PERMISSIONS = {"contents": "write", "metadata": "read"}
# GitHub environment secret strings are capped at 48 KiB; allow overhead.
_GENESIS_BASELINE_MAX_BYTES = 35 * 1024


class GenesisHeld(RuntimeError):
    """Fixed error; no response body or credential may reach logs."""


def _require(condition):
    if not condition:
        raise GenesisHeld("index journal genesis held")


def _api(client, token, method, path, *, expected=200, body=None, cap=64 * 1024, array=False, require_uncached=False, require_complete=False):
    _require(type(token) is str and 0 < len(token) <= 4096 and token.isascii() and token.strip() == token)
    url = httpx.URL(_API + path)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "JobSift-IndexGenesis/1.0",
               "Accept-Encoding": "identity"}
    if require_uncached:
        _require(method == "GET")
        headers["Cache-Control"] = "no-cache, no-store"
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = httpx.Request(method, url, headers=headers, content=None if body is None else _canonical(body),
                           extensions={"timeout": {"connect": 5, "read": 5, "write": 5, "pool": 5}})
    response = client.send(request, stream=True, follow_redirects=False)
    try:
        _require(response.status_code == expected and not response.history and response.request.url == url
                 and response.request.method == method and not response.headers.get_list("set-cookie"))
        if require_complete:
            _require(not response.headers.get_list("link") and not response.headers.get_list("content-range"))
        if require_uncached:
            _require(response.headers.get_list("age") in ([], ["0"]))
        if expected == 204:
            return None
        media = response.headers.get_list("content-type")
        lengths = response.headers.get_list("content-length")
        _require(len(media) == 1 and media[0].split(";", 1)[0].strip().lower() in {
            "application/json", "application/vnd.github+json"}
            and response.headers.get_list("content-encoding") in ([], ["identity"])
            and len(lengths) <= 1
            and (not lengths or lengths[0].isascii() and lengths[0].isdigit()
                 and 0 <= int(lengths[0]) <= cap))
        chunks = bytearray()
        for chunk in response.iter_bytes(chunk_size=8192):
            _require(len(chunks) + len(chunk) <= cap)
            chunks.extend(chunk)
        _require(not lengths or len(chunks) == int(lengths[0]))
        parsed = json.loads(chunks.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_bad_constant)
        if array:
            _require(type(parsed) is list)
            return parsed
        return _object(parsed)
    finally:
        response.close()


def _validate_run(client, env):
    head, run = env.get("GITHUB_SHA", ""), env.get("GITHUB_RUN_ID", "")
    _require(env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
             and env.get("GITHUB_REPOSITORY") == _SOURCE_REPO and env.get("GITHUB_REPOSITORY_ID") == _SOURCE_REPO_ID
             and env.get("GITHUB_REPOSITORY_OWNER_ID") == str(OWNER_ID) and env.get("GITHUB_ACTOR_ID") == str(OWNER_ID)
             and env.get("GITHUB_ACTOR") == env.get("GITHUB_TRIGGERING_ACTOR") == "NicoCipher"
             and env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_RUN_ATTEMPT") == "1"
             and env.get("GITHUB_WORKFLOW_REF") == f"{_SOURCE_REPO}/{_WORKFLOW}@refs/heads/main"
             and _sha(head, 40) and head == env.get("JOBSIFT_INDEX_GENESIS_HEAD") == env.get("GITHUB_WORKFLOW_SHA")
             and run.isascii() and run.isdigit() and 0 < len(run) <= 20 and run == env.get("JOBSIFT_INDEX_GENESIS_RUN_ID"))
    token = env.get("GITHUB_TOKEN", "")
    record = _api(client, token, "GET", f"/repos/{_SOURCE_REPO}/actions/runs/{run}")
    _require(type(record.get("id")) is int and str(record["id"]) == run and record.get("run_attempt") == 1
             and record.get("event") == "workflow_dispatch" and record.get("head_branch") == "main"
             and record.get("head_sha") == head and record.get("path") == _WORKFLOW
             and _object(record.get("repository")).get("id") == int(_SOURCE_REPO_ID)
             and _object(record.get("actor")).get("id") == OWNER_ID
             and _object(record.get("triggering_actor")).get("id") == OWNER_ID)
    ref = _api(client, token, "GET", f"/repos/{_SOURCE_REPO}/git/ref/heads/main")
    _require(ref.get("ref") == "refs/heads/main" and _object(ref.get("object")).get("sha") == head)


def _baseline(env, now):
    raw = base64.b64decode(env.get("JOBSIFT_INDEX_GENESIS_BASELINE", ""), validate=True)
    _require(0 < len(raw) <= _GENESIS_BASELINE_MAX_BYTES and _sha(env.get("JOBSIFT_INDEX_GENESIS_DIGEST"), 64)
             and hashlib.sha256(raw).hexdigest() == env["JOBSIFT_INDEX_GENESIS_DIGEST"])
    rows = decode_counter_checkpoint(raw)
    state = _decode(next(row.crawl_id for row in rows if row.query_id == "__state__"), 1024)
    # Must be separately reconciled and pinned in the protected environment.
    # Same UTC period, not an old test state or an assumed zero ledger.
    sampled = datetime.fromisoformat(state["last_at"])
    _require(state["day"] == now.date().isoformat() and state["month"] == now.strftime("%Y-%m")
             and timedelta(0) <= now - sampled <= timedelta(hours=2))
    key = base64.b64decode(env.get("JOBSIFT_INDEX_JOURNAL_AEAD_KEY", ""), validate=True)
    _require(len(key) == 32)
    deadline = min(sampled + timedelta(hours=2), now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    _require(now < deadline)
    return raw, rows, key, deadline


def _jwt(pem, now):
    _require(isinstance(pem, str) and 0 < len(pem) <= 8192)
    private = serialization.load_pem_private_key(pem.encode(), password=None)
    _require(isinstance(private, rsa.RSAPrivateKey) and private.key_size >= 2048)
    def segment(value):
        return base64.urlsafe_b64encode(_canonical(value)).rstrip(b"=")
    stamp = int(now.timestamp())
    signed = segment({"alg": "RS256", "typ": "JWT"}) + b"." + segment({"iat": stamp - 30, "exp": stamp + 240, "iss": APP_ID})
    signature = private.sign(signed, padding.PKCS1v15(), hashes.SHA256())
    return (signed + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def _install_token(client, env, now):
    jwt = _jwt(env.get("JOBSIFT_INDEX_WRITER_APP_PEM"), now)
    app = _api(client, jwt, "GET", "/app")
    _require(app.get("id") == int(APP_ID) and app.get("slug") == "nicocipher-jobsift-quota-writer"
             and _object(app.get("owner")).get("id") == OWNER_ID)
    installation = _api(client, jwt, "GET", f"/app/installations/{INSTALLATION_ID}")
    _require(installation.get("id") == int(INSTALLATION_ID) and installation.get("app_id") == int(APP_ID)
             and _object(installation.get("account")).get("id") == OWNER_ID
             and installation.get("repository_selection") == "selected" and installation.get("permissions") == _PERMISSIONS
             and installation.get("suspended_at") is None)
    result = _api(client, jwt, "POST", f"/app/installations/{INSTALLATION_ID}/access_tokens", expected=201,
                  body={"repository_ids": [int(REPOSITORY_ID)], "permissions": _PERMISSIONS})
    token = result.get("token")
    _require(type(token) is str and token.startswith("ghs_"))
    try:
        expires = datetime.fromisoformat(result["expires_at"])
        _require(result.get("permissions") == _PERMISSIONS and now < expires <= now + timedelta(minutes=61))
        accessible = _api(client, token, "GET", "/installation/repositories?per_page=100")
        repos = accessible.get("repositories")
        _require(accessible.get("total_count") == 1 and type(repos) is list and len(repos) == 1
                 and _object(repos[0]).get("id") == int(REPOSITORY_ID))
    except Exception:
        _api(client, token, "DELETE", "/installation/token", expected=204)
        raise
    return token


def _ref(client, token, expected):
    result = _api(client, token, "GET", _JOURNAL_PATH + _REF_PATH)
    obj = _object(result.get("object"))
    _require(result.get("ref") == JOURNAL_REF and obj.get("type") == "commit" and obj.get("sha") == expected)


def _check_tree(result, expected, blob, ciphertext):
    entries = result.get("tree")
    _require(result.get("sha") == expected and result.get("truncated") is False
             and type(entries) is list and len(entries) == 1)
    item = _object(entries[0])
    _require(item.get("path") == STATE_PATH and item.get("mode") == "100644" and item.get("type") == "blob"
             and item.get("sha") == blob and item.get("size") == len(ciphertext))


def _check_commit(result, sha, tree):
    parents = result.get("parents")
    _require(result.get("sha") == sha and _object(result.get("tree")).get("sha") == tree
             and type(parents) is list and len(parents) == 1 and _object(parents[0]).get("sha") == INITIAL_README_HEAD)


def _verify_rules(client, token, *, require_uncached=False):
    # The owner independently checked bypass identities in the settings UI.
    # Verify that these exact active repository rule IDs still apply now.
    expected = {(30622569, "deletion"), (30622569, "non_fast_forward"),
                (30622569, "required_linear_history"), (30622677, "update")}
    rules = _api(client, token, "GET", _JOURNAL_PATH + "/rules/branches/" + JOURNAL_REF.removeprefix("refs/heads/"),
                 array=True, require_uncached=require_uncached)
    observed = set()
    for rule in rules:
        rule = _object(rule)
        _require(rule.get("ruleset_source_type") == "Repository" and rule.get("ruleset_source") == REPOSITORY_NAME)
        observed.add((rule.get("ruleset_id"), rule.get("type")))
    _require(observed == expected and len(rules) == len(expected))


def _write_genesis(client, token, raw, rows, key, *, deadline, clock):
    _require(type(deadline) is datetime and deadline.tzinfo is UTC and clock() < deadline)
    repo = _api(client, token, "GET", _JOURNAL_PATH)
    _require(repo.get("id") == int(REPOSITORY_ID) and repo.get("full_name") == REPOSITORY_NAME
             and repo.get("private") is False and _object(repo.get("owner")).get("id") == OWNER_ID)
    _verify_rules(client, token)
    _ref(client, token, INITIAL_README_HEAD)
    ciphertext = seal_counter_checkpoint(rows, key=key, repository_id=REPOSITORY_ID, ref=JOURNAL_REF,
                                         parent=INITIAL_README_HEAD)
    blob = _git_sha("blob", ciphertext)
    result = _api(client, token, "POST", _JOURNAL_PATH + "/git/blobs", expected=201,
                  body={"encoding": "base64", "content": base64.b64encode(ciphertext).decode()})
    _require(result.get("sha") == blob)
    tree = _tree_sha(blob)
    result = _api(client, token, "POST", _JOURNAL_PATH + "/git/trees", expected=201,
                  body={"tree": [{"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": blob}]})
    _check_tree(result, tree, blob, ciphertext)
    result = _api(client, token, "POST", _JOURNAL_PATH + "/git/commits", expected=201,
                  body={"message": "Initialize encrypted JobSift quota state", "tree": tree, "parents": [INITIAL_README_HEAD]})
    child = result.get("sha")
    _require(_sha(child, 40) and child != INITIAL_README_HEAD)
    _check_commit(result, child, tree)
    _ref(client, token, INITIAL_README_HEAD)
    _require(clock() < deadline)
    result = _api(client, token, "PATCH", _JOURNAL_PATH + "/git/refs/" + JOURNAL_REF.removeprefix("refs/"),
                  body={"sha": child, "force": False})
    _require(result.get("ref") == JOURNAL_REF and _object(result.get("object")).get("sha") == child)
    _ref(client, token, child)
    _check_commit(_api(client, token, "GET", _JOURNAL_PATH + "/git/commits/" + child), child, tree)
    _check_tree(_api(client, token, "GET", _JOURNAL_PATH + "/git/trees/" + tree), tree, blob, ciphertext)
    result = _api(client, token, "GET", _JOURNAL_PATH + "/git/blobs/" + blob, cap=2 * (MAX_COUNTER_CHECKPOINT_BYTES + 28))
    _require(result.get("encoding") == "base64" and result.get("sha") == blob and result.get("size") == len(ciphertext))
    readback = base64.b64decode(result["content"].replace("\n", "").replace("\r", ""), validate=True)
    _require(readback == ciphertext and encode_counter_checkpoint(open_counter_checkpoint(
        readback, key=key, repository_id=REPOSITORY_ID, ref=JOURNAL_REF,
        parent=INITIAL_README_HEAD)) == raw)


def main():
    # Only this fixed private-environment workflow may supply the secrets and
    # independently reconciled baseline pin. No provider credential is loaded.
    token = None
    try:
        with httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False,
                          follow_redirects=False, timeout=5) as client:
            _validate_run(client, os.environ)
            now = datetime.now(UTC)
            raw, rows, key, deadline = _baseline(os.environ, now)
            token = _install_token(client, os.environ, now)
            try:
                _write_genesis(client, token, raw, rows, key, deadline=deadline, clock=lambda: datetime.now(UTC))
            finally:
                _api(client, token, "DELETE", "/installation/token", expected=204)
    except Exception:  # noqa: BLE001 -- no raw error reaches public Actions logs
        raise SystemExit("index journal genesis held; do not retry before reconciliation") from None
    print("index journal genesis confirmed; no source admission granted")


if __name__ == "__main__":
    main()
