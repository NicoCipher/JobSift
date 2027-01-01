"""Fixed Git-object adapter for the isolated index quota journal.

No credential loader, runtime proof issuer, or genesis writer is provided.
A future independently verified caller must establish exact protected repository,
installation, actor, immutable predecessor continuity, and bounded transport.
Do not infer those facts from a mutable ref or from a locally created proof.
"""
import base64
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.neon_github_journal_transport import (
    _bad_constant,
    _canonical,
    _git_sha,
    _object,
    _unique,
)
from job_scout.storage.shared_index_counter_snapshot import MAX_COUNTER_CHECKPOINT_BYTES
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    IndexCheckpointPin,
    IndexCheckpointRecord,
    IndexJournalHeld,
    _record_ok,
    _sha,
)

OWNER_ID = 155632225
APP_ID = "6416329"
INSTALLATION_ID = "198053625"
STATE_PATH = "index-quota-state.enc"
ROOT = "https://api.github.com/repos/" + REPOSITORY_NAME
REF_SUFFIX = JOURNAL_REF.removeprefix("refs/")
COMMIT_MESSAGE = "JobSift encrypted quota checkpoint"
META_CAP = 64 * 1024
MAX_JOURNAL_BYTES = MAX_COUNTER_CHECKPOINT_BYTES + 28
BLOB_RESPONSE_CAP = 2 * MAX_JOURNAL_BYTES
PROOF_TTL = timedelta(minutes=5)


@dataclass(frozen=True)
class IndexJournalFixtureWriter:
    """Injected synthetic proof only; cannot enable a real HTTP client."""
    predecessor: IndexCheckpointPin
    operation: str
    token_sha256: str = field(repr=False)
    bound_transport: httpx.BaseTransport = field(repr=False, compare=False)
    verified_at: datetime
    expires_at: datetime
    repository_id: str = REPOSITORY_ID
    app_id: str = APP_ID
    installation_id: str = INSTALLATION_ID
    exact_ref: str = JOURNAL_REF


@dataclass(frozen=True, repr=False)
class V3ChargeFixtureBinding:
    plan: object
    admission: object


@dataclass(frozen=True, repr=False)
class V3SettlementFixtureBinding:
    plan: object
    admission: object
    receipts: tuple
    floor: object


@dataclass(frozen=True, repr=False)
class V3CooldownFixtureBinding:
    plan: object
    admission: object
    reservation: object
    observed_at: datetime
    retry_after_seconds: int


@dataclass(frozen=True)
class IndexV3JournalFixtureWriter(IndexJournalFixtureWriter):
    """Exact typed synthetic V3 operation; no real transport or issuer."""

    payload: object = field(default=None, repr=False)


def _v3_fixture_payload_valid(payload, operation, now):
    from job_scout.storage.shared_index_quota import ProviderFloor, Reservation, _integer, _uuid4
    from job_scout.storage.shared_index_slot_checkpoint import _scope
    from job_scout.storage.shared_index_v3_slot_checkpoint import _authorize

    expected = {"v3_charge": V3ChargeFixtureBinding, "v3_settle": V3SettlementFixtureBinding,
                "v3_cooldown": V3CooldownFixtureBinding}
    if operation not in expected or type(payload) is not expected[operation]:
        return False
    at = payload.observed_at if operation == "v3_cooldown" else now
    _authorize(payload.plan, payload.admission, at)
    scope = _scope(payload.plan, at, allow_yub=True)

    def permit_matches(permit):
        return (type(permit) is Reservation and permit.scope == scope and permit.bootstrap is False
                and _uuid4(permit.token) and _integer(permit.ordinal, limit=len(payload.plan.attempts)-1)
                and (permit.source,permit.max_records) ==
                (payload.plan.attempts[permit.ordinal].source,payload.plan.attempts[permit.ordinal].maximum_records))

    if operation == "v3_charge":
        return True
    if operation == "v3_settle":
        return (type(payload.floor) is ProviderFloor and type(payload.receipts) is tuple
                and 1 <= len(payload.receipts) <= len(payload.plan.attempts)
                and all(type(item) is tuple and len(item)==2 and permit_matches(item[0]) and _integer(item[1])
                        for item in payload.receipts)
                and len({item[0].ordinal for item in payload.receipts})==len(payload.receipts))
    return (type(payload.observed_at) is datetime and payload.observed_at.tzinfo is UTC
            and payload.observed_at<=now<=payload.observed_at+timedelta(minutes=1)
            and permit_matches(payload.reservation) and payload.reservation.source in {"yubhub","pegel"}
            and type(payload.retry_after_seconds) is int and payload.retry_after_seconds>=0)


def _tree_sha(blob_sha):
    return _git_sha("tree", b"100644 " + STATE_PATH.encode() + b"\0" + bytes.fromhex(blob_sha))


class _IndexGitHubJournalCore:
    """Shared exact Git-object transaction; subclasses must independently authorize it."""

    def __init__(self, *, proof, token: str,
                 client: httpx.Client, clock: Callable[[], datetime]):
        self._proof = proof
        self._token = token
        self._client = client
        self._clock = clock
        self._phase = "new"
        self._at = None
        self._observed = None
        self._child = None

    def _hold(self):
        self._phase = "held"
        raise IndexJournalHeld("protected index journal held") from None

    def _client_valid(self):
        return False

    def authorize_checkpoint(self, pin, *, operation):
        self._hold()

    def _check_clock(self):
        now = self._clock()
        proof = self._proof
        if (type(now) is not datetime or now.tzinfo is not UTC or not proof.verified_at <= now < proof.expires_at
                or self._at is not None and now < self._at):
            self._hold()
        self._at = now

    def _request(self, method, path, status=200, body=None, cap=META_CAP):
        self._check_clock()
        reads = method == "GET" and self._phase in {"authorized", "advanced"} and (
            path in {"", "/git/ref/" + REF_SUFFIX}
            or re.fullmatch(r"/git/(commits|trees|blobs)/[0-9a-f]{40}", path) is not None
        )
        writes = method == "POST" and self._phase == "creating" and path in {
            "/git/blobs", "/git/trees", "/git/commits",
        }
        update = method == "PATCH" and self._phase == "advancing" and path == "/git/refs/" + REF_SUFFIX
        if not (reads or writes or update) or not self._client_valid():
            self._hold()
        url = httpx.URL(ROOT + path)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "JobSift-IndexQuotaFixture/1.0", "Accept-Encoding": "identity",
                   "Authorization": "Bearer " + self._token}
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = _canonical(body)
            if len(content) > BLOB_RESPONSE_CAP:
                self._hold()
        request = httpx.Request(method, url, headers=headers, content=content, extensions={
            "timeout": {"connect": 5, "read": 5, "write": 5, "pool": 5},
        })
        response = self._client.send(request, stream=True, follow_redirects=False)
        try:
            if (response.request.method != method or response.request.url != url
                    or response.status_code != status or response.history
                    or response.headers.get_list("set-cookie")):
                self._hold()
            media_types = response.headers.get_list("content-type")
            encodings = response.headers.get_list("content-encoding")
            lengths = response.headers.get_list("content-length")
            if (len(media_types) != 1 or "," in media_types[0]
                    or media_types[0].split(";", 1)[0].strip().lower() not in {
                        "application/json", "application/vnd.github+json"}
                    or encodings not in ([], ["identity"])
                    or len(lengths) > 1
                    or lengths and (not re.fullmatch(r"[0-9]{1,8}", lengths[0]) or int(lengths[0]) > cap)):
                self._hold()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                if len(data) + len(chunk) > cap:
                    self._hold()
                data.extend(chunk)
            if lengths and len(data) != int(lengths[0]):
                self._hold()
            value = _object(json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_bad_constant))
        finally:
            response.close()
        self._check_clock()
        return value

    def _repository(self):
        result = self._request("GET", "")
        owner = _object(result.get("owner"))
        if (type(result.get("id")) is not int or str(result["id"]) != REPOSITORY_ID
                or result.get("full_name") != REPOSITORY_NAME or result.get("private") is not False
                or type(owner.get("id")) is not int or owner["id"] != OWNER_ID or owner.get("login") != "NicoCipher"):
            self._hold()

    def _reference(self, result, expected):
        obj = _object(result.get("object"))
        if (result.get("ref") != JOURNAL_REF or obj.get("type") != "commit"
                or not _sha(expected, 40) or obj.get("sha") != expected):
            self._hold()

    def _commit(self, result, expected, *, expected_parent=None, expected_tree=None):
        tree = _object(result.get("tree"))
        parents = result.get("parents")
        if (result.get("sha") != expected or not _sha(expected, 40)
                or not _sha(tree.get("sha"), 40) or type(parents) is not list or len(parents) != 1):
            self._hold()
        parent = _object(parents[0]).get("sha")
        if (not _sha(parent, 40) or parent == expected
                or expected_parent is not None and parent != expected_parent
                or expected_tree is not None and tree["sha"] != expected_tree):
            self._hold()
        return parent, tree["sha"]

    def _tree(self, result, expected, *, expected_blob=None, expected_size=None):
        entries = result.get("tree")
        if (result.get("sha") != expected or not _sha(expected, 40) or result.get("truncated") is not False
                or type(entries) is not list or len(entries) != 1):
            self._hold()
        item = _object(entries[0])
        blob, size = item.get("sha"), item.get("size")
        if (item.get("path") != STATE_PATH or item.get("mode") != "100644" or item.get("type") != "blob"
                or not _sha(blob, 40) or _tree_sha(blob) != expected
                or type(size) is not int or not 28 < size <= MAX_JOURNAL_BYTES
                or expected_blob is not None and blob != expected_blob
                or expected_size is not None and size != expected_size):
            self._hold()
        return blob, size

    def _blob(self, result, expected, size):
        text = result.get("content")
        if (result.get("sha") != expected or result.get("encoding") != "base64"
                or type(result.get("size")) is not int or result["size"] != size or type(text) is not str):
            self._hold()
        normalized = text.replace("\n", "").replace("\r", "")
        data = base64.b64decode(normalized, validate=True)
        if len(data) != size or base64.b64encode(data).decode() != normalized or _git_sha("blob", data) != expected:
            self._hold()
        return data

    def _read_record(self, expected, expected_parent):
        # Never follow a URL from provider JSON or a foreign/stale ref SHA.
        self._reference(self._request("GET", "/git/ref/" + REF_SUFFIX), expected)
        parent, tree = self._commit(self._request("GET", "/git/commits/" + expected), expected,
                                    expected_parent=expected_parent)
        blob, size = self._tree(self._request("GET", "/git/trees/" + tree), tree)
        sealed = self._blob(self._request("GET", "/git/blobs/" + blob, cap=BLOB_RESPONSE_CAP), blob, size)
        return IndexCheckpointRecord(expected, parent, sealed)

    def read_checkpoint(self):
        try:
            if self._phase == "authorized":
                self._repository()
                pin = self._proof.predecessor
                record = self._read_record(pin.head, pin.parent)
                if (record.parent != pin.parent
                        or hashlib.sha256(record.ciphertext).hexdigest() != pin.ciphertext_sha256):
                    self._hold()
                self._observed = record
                self._phase = "observed"
                return record
            if self._phase == "advanced":
                record = self._read_record(self._child.head, self._child.parent)
                if record != self._child:
                    self._hold()
                self._phase = "complete"
                return record
            self._hold()
        except Exception:  # noqa: BLE001 -- static error, no raw response or retry.
            self._hold()

    def confirmed_successor_pin(self):
        """Only the exact independently read-back child, never a mutable ref self-pin."""
        if self._phase != "complete" or not _record_ok(self._child):
            self._hold()
        return IndexCheckpointPin(self._child.head,self._child.parent,hashlib.sha256(self._child.ciphertext).hexdigest())

    def create_checkpoint(self, parent, ciphertext):
        try:
            if (self._phase != "observed" or parent != self._observed.head
                    or type(ciphertext) is not bytes or not 28 < len(ciphertext) <= MAX_JOURNAL_BYTES
                    or ciphertext == self._observed.ciphertext):
                self._hold()
            self._phase = "creating"
            blob = _git_sha("blob", ciphertext)
            response = self._request("POST", "/git/blobs", 201,
                                     {"content": base64.b64encode(ciphertext).decode(), "encoding": "base64"})
            if response.get("sha") != blob:
                self._hold()
            tree = _tree_sha(blob)
            response = self._request("POST", "/git/trees", 201, {
                "tree": [{"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": blob}],
            })
            self._tree(response, tree, expected_blob=blob, expected_size=len(ciphertext))
            response = self._request("POST", "/git/commits", 201, {
                "message": COMMIT_MESSAGE, "tree": tree, "parents": [parent],
            })
            child_sha = response.get("sha")
            self._commit(response, child_sha, expected_parent=parent, expected_tree=tree)
            child = IndexCheckpointRecord(child_sha, parent, ciphertext)
            if not _record_ok(child):
                self._hold()
            self._child = child
            self._phase = "child"
            return child
        except Exception:  # noqa: BLE001 -- orphaned objects are never retried/refunded.
            self._hold()

    def advance_nonforce(self, expected, child):
        try:
            if (self._phase != "child" or expected != self._observed.head
                    or child != self._child.head or self._child.parent != expected):
                self._hold()
            self._phase = "advancing"
            result = self._request("PATCH", "/git/refs/" + REF_SUFFIX, 200, {"sha": child, "force": False})
            self._reference(result, child)
            self._phase = "advanced"
            return True
        except Exception:  # noqa: BLE001 -- conflict/unknown acknowledgement holds permanently.
            self._hold()


class IndexGitHubJournalFixtureTransport(_IndexGitHubJournalCore):
    """Unchanged exact one-step mock-only fixture authority."""

    def _client_valid(self):
        client = self._client
        return (
            type(client) is httpx.Client
            and type(client._transport) is httpx.MockTransport
            and client._transport is self._proof.bound_transport
            and not client.trust_env and client.auth is None
            and not any(client.event_hooks.values()) and not any(client._mounts.values())
            and not client.follow_redirects and not client.cookies and not client.params
            and not any(key in client.headers for key in ("authorization", "proxy-authorization", "cookie"))
        )

    def authorize_checkpoint(self, pin, *, operation):
        try:
            proof = self._proof
            normal = (type(proof) is IndexJournalFixtureWriter
                      and operation in {"charge", "settle", "bootstrap_charge", "bootstrap_settle"})
            v3 = (type(proof) is IndexV3JournalFixtureWriter
                  and _v3_fixture_payload_valid(proof.payload, operation, proof.verified_at))
            if (self._phase != "new" or not (normal or v3)
                    or type(pin) is not IndexCheckpointPin or pin != proof.predecessor
                    or not _sha(pin.head, 40) or not _sha(pin.parent, 40)
                    or pin.head in {pin.parent, INITIAL_README_HEAD}
                    or not _sha(pin.ciphertext_sha256, 64)
                    or operation != proof.operation
                    or proof.repository_id != REPOSITORY_ID or proof.app_id != APP_ID
                    or proof.installation_id != INSTALLATION_ID or proof.exact_ref != JOURNAL_REF
                    or type(self._token) is not str or not re.fullmatch(r"[!-~]{1,512}", self._token)
                    or not _sha(proof.token_sha256, 64)
                    or not hmac.compare_digest(hashlib.sha256(self._token.encode()).hexdigest(), proof.token_sha256)
                    or type(proof.verified_at) is not datetime or proof.verified_at.tzinfo is not UTC
                    or type(proof.expires_at) is not datetime or proof.expires_at.tzinfo is not UTC
                    or not proof.verified_at < proof.expires_at <= proof.verified_at + PROOF_TTL
                    or not self._client_valid()):
                self._hold()
            self._check_clock()
            self._phase = "authorized"
            return True
        except Exception:  # noqa: BLE001 -- static hold, no raw response or retry.
            self._hold()


    def validate_v3_payload(self, operation, *, now, checkpoint, **actual):
        """One exact operation in the same synthetic Git transaction."""
        try:
            proof = self._proof
            self._check_clock()
            if (self._phase != "observed" or type(proof) is not IndexV3JournalFixtureWriter
                    or type(now) is not datetime or now.tzinfo is not UTC or now != self._at
                    or operation != proof.operation or not _v3_fixture_payload_valid(proof.payload,operation,now)):
                self._hold()
            fields = {"v3_charge":("plan","admission"),
                      "v3_settle":("receipts","floor"),
                      "v3_cooldown":("plan","admission","reservation","observed_at","retry_after_seconds")}
            expected = fields[operation]
            if set(actual) != set(expected) or any(type(actual[name]) is not type(getattr(proof.payload,name))
                    or actual[name] != getattr(proof.payload,name) for name in expected):
                self._hold()
            if operation != "v3_charge":
                from job_scout.storage.shared_index_counter_snapshot import (
                    decode_counter_checkpoint,
                )
                from job_scout.storage.shared_index_quota import (
                    _RUN_LIMIT,
                    _RUN_PREFIX,
                    _decode,
                    _validate_run,
                )
                from job_scout.storage.shared_index_slot_checkpoint import _scope
                from job_scout.storage.shared_index_v3_slot_checkpoint import _RestoredV2Quota

                # A coincidentally equal aggregate cap and one matching receipt
                # do not establish the original combined plan. Inspect only
                # the existing authenticated, already-read run image.
                at = proof.payload.observed_at if operation == "v3_cooldown" else now
                scope = _scope(proof.payload.plan,at,allow_yub=True)
                rows = [row for row in decode_counter_checkpoint(checkpoint)
                        if row.query_id == _RUN_PREFIX + scope.run_id]
                if len(rows) != 1:
                    self._hold()
                run = _decode(rows[0].crawl_id,_RUN_LIMIT)
                _validate_run(run,scope,rows[0].page,sources=_RestoredV2Quota._sources)
                if tuple((attempt[1],attempt[2]) for attempt in run["attempts"]) != tuple(
                    (attempt.source,attempt.maximum_records) for attempt in proof.payload.plan.attempts
                ):
                    self._hold()
            self._check_clock()
            return True
        except Exception:  # noqa: BLE001 -- generic permanent hold.
            self._hold()
