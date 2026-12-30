"""Isolated proof of a server-created scheduled slot; never live transport.

GitHub schedule dispatch can be delayed. This authenticates the run's own
server-created time, not the intended cron occurrence. An approved slot is
global across regions and owners, and is still subject to the existing
atomic grant claim. A public response alone does not authorize sourcing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.shared_index_session import scheduled_scope_id

_REPOSITORY = "NicoCipher/JobSift"
_REPOSITORY_ID = 1356268330  # Existing repository ID, independently recorded.
_OWNER = "NicoCipher"
_WORKFLOW_PATH = ".github/workflows/live-source-discovery.yml"
_WORKFLOW_NAME = "Discover and Admit Live Sources"
_REF = "refs/heads/main"
_CRON = "43 0,8,16 * * *"
_API = f"https://api.github.com/repos/{_REPOSITORY}"
_MAX_BODY = 64 * 1024
_SLOT_WINDOW = timedelta(minutes=30)


@dataclass(frozen=True)
class VerifiedServerCreatedSlot:
    run_id: int
    workflow_id: int
    head_sha: str
    created_at: datetime
    started_at: datetime
    slot: datetime

    @property
    def scope_id(self) -> str:
        return scheduled_scope_id(self.slot)

    @property
    def grant_id(self) -> str:
        return self.scope_id.split(":", 1)[1]


def _integer(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _numeric_context(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise ValueError
    number = int(value)
    if not _integer(number):
        raise ValueError
    return number


def _utc_now(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError
    return value.astimezone(UTC)


def _server_time(value: object) -> datetime:
    # GitHub REST documents UTC ISO-8601 timestamps. Do not invent seconds,
    # timezones, or convert a date-only field into a publication slot.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError
    return datetime.fromisoformat(value).astimezone(UTC)


def _slot(at: datetime) -> datetime:
    return at.replace(hour=(at.hour // 8) * 8, minute=43, second=0, microsecond=0)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError


def _context(env: Mapping[str, str], expected_workflow_id: int) -> tuple[int, int, str]:
    required = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": _REPOSITORY,
        "GITHUB_REPOSITORY_ID": str(_REPOSITORY_ID),
        "GITHUB_REPOSITORY_OWNER": _OWNER,
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REF": _REF,
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW": _WORKFLOW_NAME,
        "GITHUB_WORKFLOW_REF": f"{_REPOSITORY}/{_WORKFLOW_PATH}@{_REF}",
        "JOBSIFT_DISCOVERY_CRON": _CRON,
    }
    if not _integer(expected_workflow_id) or any(env.get(key) != value for key, value in required.items()):
        raise ValueError
    sha = env.get("GITHUB_SHA", "")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40 or env.get("GITHUB_WORKFLOW_SHA") != sha:
        raise ValueError
    return _numeric_context(env.get("GITHUB_RUN_ID")), _numeric_context(env.get("GITHUB_REPOSITORY_OWNER_ID")), sha


def _self_repository(value: object, owner_id: int) -> bool:
    return (
        isinstance(value, dict)
        and _integer(value.get("id")) and value["id"] == _REPOSITORY_ID
        and value.get("full_name") == _REPOSITORY and value.get("private") is False
        and isinstance(value.get("owner"), dict)
        and _integer(value["owner"].get("id")) and value["owner"]["id"] == owner_id
        and value["owner"].get("login") == _OWNER
    )


def _bounded_body(response: httpx.Response) -> dict:
    if response.status_code != 200 or response.history:
        raise ValueError
    content_types = response.headers.get_list("content-type")
    if len(content_types) != 1 or "," in content_types[0] or content_types[0].split(";", 1)[0].strip().lower() not in {
        "application/json", "application/vnd.github+json",
    }:
        raise ValueError
    if response.headers.get("content-encoding", "").lower() not in {"", "identity"}:
        raise ValueError
    length = response.headers.get("content-length")
    if length is not None and (not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > _MAX_BODY):
        raise ValueError
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=8192):
        if len(body) + len(chunk) > _MAX_BODY:
            raise ValueError
        body.extend(chunk)
    if length is not None and len(body) != int(length):
        raise ValueError
    value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise TypeError
    return value


def verify_server_created_slot(
    *,
    env: Mapping[str, str],
    expected_workflow_id: int,
    client: httpx.Client,
    clock: Callable[[], datetime],
) -> VerifiedServerCreatedSlot:
    """Validate a single anonymous public run response using fake transport only.

    The expected workflow ID must already be independently pinned; the response
    cannot establish its own authority. Host, path and repository are fixed.
    The current code cannot construct or use a real network client here.
    """
    try:
        run_id, owner_id, sha = _context(env, expected_workflow_id)
        if (
            type(client) is not httpx.Client
            or type(client._transport) is not httpx.MockTransport
            or client.trust_env or client.auth is not None
            or any(client.event_hooks.values()) or any(client._mounts.values())
            or client.follow_redirects or client.cookies or client.params
            or any(key in client.headers for key in ("authorization", "proxy-authorization", "cookie"))
        ):
            raise ValueError
        before = _utc_now(clock)
        slot = _slot(before)
        if not slot <= before < slot + _SLOT_WINDOW:
            raise ValueError
        url = httpx.URL(f"{_API}/actions/runs/{run_id}")
        # Build one fixed request, not from caller headers, auth, links or URLs.
        request = httpx.Request("GET", url, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "JobSift-RunAuthority/1.0",
            "Accept-Encoding": "identity",
        })
        response = client.send(request, stream=True, follow_redirects=False)
        try:
            if response.request.method != "GET" or response.request.url != url:
                raise ValueError
            metadata = _bounded_body(response)
        finally:
            response.close()
        after = _utc_now(clock)
        if not before <= after < slot + _SLOT_WINDOW:
            raise ValueError
        if (
            not _integer(metadata.get("id")) or metadata["id"] != run_id
            or not _integer(metadata.get("workflow_id")) or metadata["workflow_id"] != expected_workflow_id
            or metadata.get("name") != _WORKFLOW_NAME or metadata.get("path") not in {_WORKFLOW_PATH, _WORKFLOW_PATH + "@main"}
            or metadata.get("url") != str(url)
            or metadata.get("workflow_url") != f"{_API}/actions/workflows/{expected_workflow_id}"
            or metadata.get("event") != "schedule" or metadata.get("head_branch") != "main"
            or not _integer(metadata.get("run_attempt")) or metadata["run_attempt"] != 1
            or metadata.get("head_sha") != sha or metadata.get("status") != "in_progress"
            or "conclusion" not in metadata or metadata["conclusion"] is not None
            or not _self_repository(metadata.get("repository"), owner_id)
            or not _self_repository(metadata.get("head_repository"), owner_id)
        ):
            raise ValueError
        created = _server_time(metadata.get("created_at"))
        started = _server_time(metadata.get("run_started_at"))
        if not slot <= created <= started <= before or _slot(created) != slot or _slot(started) != slot:
            raise ValueError
        # Identity is tied to the validated server creation slot, not a
        # fresh local wall-clock reading or each individual run identifier.
        return VerifiedServerCreatedSlot(run_id, expected_workflow_id, sha, created, started, _slot(created))
    except Exception:  # noqa: BLE001 - all untrusted transport/metadata details redacted
        # The public body/headers and untrusted transport exception are never
        # included in output; no retry/fallback or downstream grant.
        raise ValueError("shared quota hosted run authority unavailable") from None
