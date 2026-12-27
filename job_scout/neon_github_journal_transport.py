"""Fixed Git-object transport for the existing shared reservation journal.

No live constructor, issuer, ref, credentials or workflow configuration.
Future protected authority must independently verify repository protection,
writer exclusivity, no rollback, exact runtime/claim/token and egress policy.
This code only accepts the specific injected client/transport in that proof.
All tests use MockTransport; no actual GitHub state is established here.
"""

import base64
import hashlib
import hmac
import json
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.neon_transfer_budget import SharedTransferClaim, _hex
from job_scout.neon_transfer_journal import (
    DEDICATED_REF,
    DEDICATED_REPOSITORY,
    DEDICATED_REPOSITORY_ID,
    MAX_JOURNAL_BYTES,
    SOURCE_REPOSITORY,
    SOURCE_REPOSITORY_ID,
    JournalRecord,
    JournalScope,
    PinnedJournalPredecessor,
    _dedicated_scope,
    _pin_valid,
    _record_valid,
    _scope_valid,
    _source_claim_matches,
)

# A prospective exact scope only; no such branch is created/authorized here.
REPOSITORY = SOURCE_REPOSITORY
REPOSITORY_ID = SOURCE_REPOSITORY_ID
OWNER_ID = 155632225
JOURNAL_REF = DEDICATED_REF
STATE_PATH = "neon-transfer-state.enc"
ROOT = "https://api.github.com/repos/" + REPOSITORY
DEDICATED_ROOT = "https://api.github.com/repos/" + DEDICATED_REPOSITORY
REF_SUFFIX = JOURNAL_REF.removeprefix("refs/")
COMMIT_MESSAGE = "JobSift protected transfer checkpoint"
META_CAP = 64 * 1024
BLOB_RESPONSE_CAP = 2 * MAX_JOURNAL_BYTES
PROOF_TTL = timedelta(minutes=5)


class GitHubJournalHeld(RuntimeError):
    """Never includes request paths, provider bodies or token values."""


@dataclass(frozen=True)
class VerifiedGitHubJournalWriter:
    """Injected independently established proof, not an issuer or user input.

    The actual runtime must authenticate these facts, token and exact client
    transport out of band before constructing this type. Booleans/shape alone
    do not constitute authorization. No real proof constructor is supplied.
    """
    scope: JournalScope = field(repr=False)
    predecessor: PinnedJournalPredecessor = field(repr=False)
    claim: SharedTransferClaim = field(repr=False)
    token_sha256: str = field(repr=False)
    proof_sha256: str = field(repr=False)
    bound_transport: httpx.BaseTransport = field(repr=False, compare=False)
    writer_id: str = field(repr=False)
    repository_private: bool
    verified_at: datetime
    expires_at: datetime
    protected_ref_verified: bool
    no_force_delete_verified: bool
    exclusive_writer_verified: bool
    contents_write_verified: bool
    continuity_verified: bool
    transport_policy_verified: bool


def _transport_scope(scope):
    # Both routes are immutable literals. No caller-selected repository or
    # branch is permitted. The original route remains for existing fixtures.
    return (
        _scope_valid(scope)
        and scope.ref == JOURNAL_REF
        and (
            _dedicated_scope(scope)
            or (scope.repository_id, scope.repository_name) == (REPOSITORY_ID, REPOSITORY)
        )
    )


def _git_sha(kind, content):
    return hashlib.sha1(kind.encode() + b" " + str(len(content)).encode() + b"\0" + content,
                        usedforsecurity=False).hexdigest()


def _tree_sha(blob_sha):
    return _git_sha("tree", b"100644 " + STATE_PATH.encode() + b"\0" + bytes.fromhex(blob_sha))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError
        data[key] = value
    return data


def _bad_constant(_):
    raise ValueError


def _object(value):
    if type(value) is not dict:
        raise ValueError
    return value


class GitHubJournalTransport:
    """One admitted claim's exact Git-object transaction, never replayed.

    The supplied client must already be a trusted, bounded, no-retry TLS
    transport, bound to the independently verified proof. No environment
    proxy, auth, cookies, hooks, redirects, arbitrary mounts or returned
    URLs are used. A lost PATCH acknowledgement can never grant authority.
    """

    def __init__(self, *, proof: VerifiedGitHubJournalWriter, token: str,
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
        raise GitHubJournalHeld("protected journal transport held") from None

    def _client_valid(self):
        client = self._client
        if not (
            type(client) is httpx.Client
            and type(client._transport) in {httpx.MockTransport, httpx.HTTPTransport}
            and client._transport is self._proof.bound_transport
            and not client.trust_env and client.auth is None
            and not any(client.event_hooks.values()) and not any(client._mounts.values())
            and not client.follow_redirects and not client.cookies and not client.params
            and not any(key in client.headers for key in ("authorization", "proxy-authorization", "cookie"))
        ):
            return False
        if type(client._transport) is httpx.MockTransport:
            return True
        # A future injected direct HTTPTransport must also have explicit
        # no-retry/no-proxy TLS verification. Unknown transport internals
        # hold rather than assuming safe defaults after a library change.
        import httpcore

        pool = client._transport._pool
        context = getattr(pool, "_ssl_context", None)
        return (
            type(pool) is httpcore.ConnectionPool and getattr(pool, "_proxy", None) is None
            and type(getattr(pool, "_retries", None)) is int and pool._retries == 0
            and getattr(pool, "_uds", None) is None
            and isinstance(context, ssl.SSLContext)
            and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
        )

    def _check_clock(self):
        now = self._clock()
        proof = self._proof
        if (type(now) is not datetime or now.tzinfo is not UTC or not proof.verified_at <= now < proof.expires_at
                or self._at is not None and now < self._at):
            self._hold()
        self._at = now

    def _writer_attestation_valid(self, proof, now):
        # Shared with the separately typed, one-time dedicated genesis adapter.
        # This checks supplied proof shape; it does not issue that proof.
        return (
            type(proof.writer_id) is str and re.fullmatch(r"[1-9][0-9]{0,19}", proof.writer_id)
            and type(proof.repository_private) is bool
            and _hex(proof.proof_sha256, 64) and _hex(proof.token_sha256, 64)
            and type(self._token) is str and re.fullmatch(r"[!-~]{1,512}", self._token)
            and hmac.compare_digest(hashlib.sha256(self._token.encode()).hexdigest(), proof.token_sha256)
            and all(value is True for value in (
                proof.protected_ref_verified, proof.no_force_delete_verified,
                proof.exclusive_writer_verified, proof.contents_write_verified,
                proof.continuity_verified, proof.transport_policy_verified))
            and type(proof.verified_at) is datetime and proof.verified_at.tzinfo is UTC
            and type(proof.expires_at) is datetime and proof.expires_at.tzinfo is UTC
            and proof.verified_at < proof.expires_at <= proof.verified_at + PROOF_TTL
            and type(now) is datetime and now.tzinfo is UTC
            and proof.verified_at <= now < proof.expires_at
            and self._client_valid()
        )

    def authorize_claim(self, scope, pin, claim, now):
        try:
            proof = self._proof
            if (self._phase != "new" or type(proof) is not VerifiedGitHubJournalWriter
                    or not _transport_scope(scope)
                    or scope != proof.scope or not _pin_valid(pin) or pin != proof.predecessor
                    or type(claim) is not SharedTransferClaim or claim != proof.claim
                    or not _source_claim_matches(scope, claim)
                    # Owner-selected public ledger stores only encrypted state.
                    or (_dedicated_scope(scope) and proof.repository_private is not False)
                    or not self._writer_attestation_valid(proof, now)):
                self._hold()
            self._at = now
            self._check_clock()
            self._phase = "authorized"
            return True
        except Exception:  # noqa: BLE001 -- closed, no private exception or request.
            self._phase = "held"
            return False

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
        root = DEDICATED_ROOT if _dedicated_scope(self._proof.scope) else ROOT
        url = httpx.URL(root + path)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "JobSift-TransferJournal/1.0", "Accept-Encoding": "identity",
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

    def _check_scope(self, scope):
        if scope != self._proof.scope or not _transport_scope(scope):
            self._hold()

    def _repository(self):
        result = self._request("GET", "")
        owner = _object(result.get("owner"))
        expected_id, expected_name = (
            (DEDICATED_REPOSITORY_ID, DEDICATED_REPOSITORY) if _dedicated_scope(self._proof.scope)
            else (REPOSITORY_ID, REPOSITORY)
        )
        if (type(result.get("id")) is not int or str(result["id"]) != expected_id
                or result.get("full_name") != expected_name or result.get("private") is not self._proof.repository_private
                or type(owner.get("id")) is not int or owner["id"] != OWNER_ID or owner.get("login") != "NicoCipher"):
            self._hold()

    def _reference(self, result, expected):
        obj = _object(result.get("object"))
        if (result.get("ref") != JOURNAL_REF or obj.get("type") != "commit"
                or not _hex(expected, 40) or obj.get("sha") != expected):
            self._hold()

    def _commit(self, result, expected, *, expected_parent=None, expected_tree=None):
        tree = _object(result.get("tree"))
        parents = result.get("parents")
        if (result.get("sha") != expected or not _hex(expected, 40)
                or not _hex(tree.get("sha"), 40) or type(parents) is not list or len(parents) != 1):
            self._hold()
        parent = _object(parents[0]).get("sha")
        if (not _hex(parent, 40) or parent == expected
                or expected_parent is not None and parent != expected_parent
                or expected_tree is not None and tree["sha"] != expected_tree):
            self._hold()
        return parent, tree["sha"]

    def _tree(self, result, expected, *, expected_blob=None, expected_size=None):
        entries = result.get("tree")
        if (result.get("sha") != expected or not _hex(expected, 40) or result.get("truncated") is not False
                or type(entries) is not list or len(entries) != 1):
            self._hold()
        item = _object(entries[0])
        blob, size = item.get("sha"), item.get("size")
        if (item.get("path") != STATE_PATH or item.get("mode") != "100644" or item.get("type") != "blob"
                or not _hex(blob, 40) or _tree_sha(blob) != expected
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
        return JournalRecord(expected, parent, sealed)

    def read_head(self, scope):
        try:
            self._check_scope(scope)
            if self._phase == "authorized":
                self._repository()
                pin = self._proof.predecessor
                record = self._read_record(pin.head_sha, pin.parent_sha)
                if (record.parent_sha != pin.parent_sha
                        or hashlib.sha256(record.ciphertext).hexdigest() != pin.ciphertext_sha256):
                    self._hold()
                self._observed = record
                self._phase = "observed"
                return record
            if self._phase == "advanced":
                record = self._read_record(self._child.head_sha, self._child.parent_sha)
                if record != self._child:
                    self._hold()
                self._phase = "complete"
                return record
            self._hold()
        except Exception:  # noqa: BLE001 -- static error, no raw response or retry.
            self._hold()

    def create_child(self, scope, parent, ciphertext):
        try:
            self._check_scope(scope)
            if (self._phase != "observed" or parent != self._observed.head_sha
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
            child = JournalRecord(child_sha, parent, ciphertext)
            if not _record_valid(child):
                self._hold()
            self._child = child
            self._phase = "child"
            return child
        except Exception:  # noqa: BLE001 -- orphaned objects are never retried/refunded.
            self._hold()

    def advance_nonforce(self, scope, expected, child):
        try:
            self._check_scope(scope)
            if (self._phase != "child" or expected != self._observed.head_sha
                    or child != self._child.head_sha or self._child.parent_sha != expected):
                self._hold()
            self._phase = "advancing"
            result = self._request("PATCH", "/git/refs/" + REF_SUFFIX, 200, {"sha": child, "force": False})
            self._reference(result, child)
            self._phase = "advanced"
            return True
        except Exception:  # noqa: BLE001 -- conflict/unknown acknowledgement holds permanently.
            self._hold()
