"""Mock-only exact own-run metadata; no GitHub workflow dispatch or network."""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout import scoped_publication_workflow as workflow
from job_scout.github_run_authority import verify_server_created_slot
from job_scout.publication_grant_policy import scheduled_slot_policy
from job_scout.shared_index_session import scheduled_scope_id

REPO = "NicoCipher/JobSift"
REPO_ID = 1356268330
OWNER_ID = 90001  # Synthetic context, not an observed actual owner ID.
WORKFLOW_ID = 90002  # Synthetic expected pin; never inferred from response.
RUN_ID = 90003
SHA = "a" * 40
PATH = ".github/workflows/live-source-discovery.yml"
NAME = "Discover and Admit Live Sources"
URL = f"https://api.github.com/repos/{REPO}/actions/runs/{RUN_ID}"
SLOT = datetime(2026, 12, 25, 8, 43, tzinfo=UTC)
NOW = SLOT + timedelta(minutes=10)
ENV = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_REPOSITORY": REPO,
    "GITHUB_REPOSITORY_ID": str(REPO_ID),
    "GITHUB_REPOSITORY_OWNER": "NicoCipher",
    "GITHUB_REPOSITORY_OWNER_ID": str(OWNER_ID),
    "GITHUB_EVENT_NAME": "schedule",
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_RUN_ID": str(RUN_ID),
    "GITHUB_WORKFLOW": NAME,
    "GITHUB_WORKFLOW_REF": f"{REPO}/{PATH}@refs/heads/main",
    "GITHUB_SHA": SHA,
    "GITHUB_WORKFLOW_SHA": SHA,
    "JOBSIFT_DISCOVERY_CRON": "43 0,8,16 * * *",
}


def metadata():
    repository = {
        "id": REPO_ID, "full_name": REPO, "private": False,
        "owner": {"id": OWNER_ID, "login": "NicoCipher"},
    }
    return {
        "id": RUN_ID, "workflow_id": WORKFLOW_ID, "head_sha": SHA,
        "name": NAME, "path": PATH, "url": URL,
        "workflow_url": f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW_ID}",
        "event": "schedule", "head_branch": "main", "run_attempt": 1,
        "status": "in_progress", "conclusion": None,
        "created_at": "2026-12-25T08:44:00Z", "run_started_at": "2026-12-25T08:45:00Z",
        "repository": repository, "head_repository": deepcopy(repository),
    }


def mock_client(handler, **kwargs):
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False, **kwargs)


def verify(client, *, env=None, pin=WORKFLOW_ID, clock=lambda: NOW):
    return verify_server_created_slot(
        env=ENV if env is None else env, expected_workflow_id=pin, client=client, clock=clock,
    )


@pytest.mark.parametrize("path", [PATH, PATH + "@main"])
def test_one_anonymous_fixed_get_yields_existing_global_slot_id(path):
    attempts = []

    def handler(request):
        attempts.append(request)
        assert request.method == "GET" and str(request.url) == URL
        assert "authorization" not in request.headers and "cookie" not in request.headers
        assert "proxy-authorization" not in request.headers
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, json={**metadata(), "path": path})

    with mock_client(handler) as client:
        result = verify(client)
    assert len(attempts) == 1
    assert result.run_id == RUN_ID and result.workflow_id == WORKFLOW_ID
    assert result.slot == SLOT and result.scope_id == scheduled_scope_id(SLOT)
    assert result.grant_id == scheduled_scope_id(SLOT).split(":", 1)[1]
    assert result.created_at == SLOT + timedelta(minutes=1)
    assert result.started_at == SLOT + timedelta(minutes=2)
    # Compare the real recurring one-global-slot grant derivation. Two
    # distinct server runs in one slot deliberately get the same UUID.
    policy = {
        "version": "publication-preparation-recurring-v1",
        "client_id": "synthetic-client", "profile_id": "synthetic-profile",
        "destination_id": "synthetic-destination", "brief_sha256": "a" * 64,
        "destination_sha256": "b" * 64, "provider_boards": [["teamtailor", ["synthetic-board"]]],
        "valid_from": SLOT.isoformat(), "valid_until": (SLOT + timedelta(days=1)).isoformat(),
        "max_requests": 15,
    }
    grant = json.loads(scheduled_slot_policy(json.dumps(policy).encode(), now=result.created_at))
    assert grant["grant_id"] == result.grant_id
    with mock_client(lambda _: httpx.Response(200, json={**metadata(), "id": RUN_ID + 1, "url": URL[:-1] + "4"})) as client:
        duplicate_slot = verify(client, env={**ENV, "GITHUB_RUN_ID": str(RUN_ID + 1)})
    assert duplicate_slot.scope_id == result.scope_id


@pytest.mark.parametrize(("field", "bad"), [
    ("GITHUB_ACTIONS", "false"), ("GITHUB_RUN_ID", "090003"),
    ("GITHUB_RUN_ID", "90003/../1"), ("GITHUB_REPOSITORY_ID", "0"),
    ("GITHUB_REPOSITORY", "Other/JobSift"), ("GITHUB_REPOSITORY_OWNER_ID", "true"),
    ("GITHUB_REPOSITORY_OWNER", "foreign"), ("GITHUB_EVENT_NAME", "workflow_dispatch"),
    ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_REF", "refs/heads/develop"),
    ("GITHUB_WORKFLOW_REF", f"{REPO}/{PATH}@refs/heads/develop"),
    ("GITHUB_WORKFLOW_SHA", "b" * 40), ("GITHUB_SHA", "0" * 40),
    ("JOBSIFT_DISCOVERY_CRON", "0 * * * *"),
])
def test_invalid_local_context_cannot_make_metadata_get(field, bad):
    with mock_client(lambda _: pytest.fail("no GET")) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client, env={**ENV, field: bad})


@pytest.mark.parametrize("pin", [None, True, 0, "90002"])
def test_missing_or_invalid_workflow_pin_no_get(pin):
    with mock_client(lambda _: pytest.fail("no GET")) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client, pin=pin)


@pytest.mark.parametrize(("field", "bad"), [
    ("id", RUN_ID + 1), ("id", True), ("workflow_id", WORKFLOW_ID + 1),
    ("path", PATH + "@refs/heads/main"), ("name", "Other"), ("head_sha", "b" * 40),
    ("head_branch", "develop"), ("event", "workflow_dispatch"), ("run_attempt", 2),
    ("run_attempt", True), ("status", "queued"), ("conclusion", "success"),
    ("workflow_url", "https://other.invalid/"), ("url", URL + "/attempts/1"),
    ("created_at", "2026-12-25T00:45:00Z"),  # Delayed across slot, no backfill.
    ("created_at", "2026-12-25T08:42:59Z"),
    ("created_at", "2026-12-25T08:46:00Z"),  # Created after start.
    ("run_started_at", "2026-12-25T08:53:01Z"),
    ("created_at", "2026-12-25T08:44:00"), ("created_at", "2026-12-25"),
])
def test_unproved_metadata_is_rejected_after_one_get(field, bad):
    attempts = []
    with mock_client(lambda req: attempts.append(req) or httpx.Response(200, json={**metadata(), field: bad})) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client)
    assert len(attempts) == 1


@pytest.mark.parametrize("which", ["repository", "head_repository"])
@pytest.mark.parametrize("change", [{"id": 42}, {"full_name": "Foreign/JobSift"}, {"private": True}, {"owner": {"id": OWNER_ID + 1, "login": "NicoCipher"}}])
def test_foreign_repo_or_owner_is_rejected(which, change):
    value = metadata()
    value[which].update(change)
    with mock_client(lambda _: httpx.Response(200, json=value)) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client)


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"location": "https://elsewhere.invalid/"}),
    httpx.Response(403), httpx.Response(429), httpx.Response(503),
    httpx.Response(200, text="not json"),
    httpx.Response(200, content=b"{}", headers=[("content-type", "application/json; charset=utf8"), ("content-type", "text/html")]),
    httpx.Response(200, content=b'{"id":1,"id":2}', headers={"content-type": "application/json"}),
    httpx.Response(200, content=b" " * 65537, headers={"content-type": "application/json"}),
    httpx.Response(200, content=b"{}", headers={"content-type": "application/json", "content-length": "65537"}),
])
def test_ambiguous_http_or_oversize_response_no_retry(response):
    attempts = []
    with mock_client(lambda req: attempts.append(req) or response) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client)
    assert len(attempts) == 1


@pytest.mark.parametrize("options", [
    {"auth": ("x", "y")}, {"headers": {"Authorization": "secret"}},
    {"headers": {"Cookie": "secret"}}, {"cookies": {"test": "secret"}},
    {"params": {"x": "y"}}, {"follow_redirects": True},
    {"event_hooks": {"request": [lambda _: pytest.fail("hook")]}},
])
def test_unapproved_client_no_get(options):
    with mock_client(lambda _: pytest.fail("no GET"), **options) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client)


@pytest.mark.parametrize("before,after", [
    (SLOT - timedelta(seconds=1), SLOT),
    (SLOT + timedelta(minutes=30), SLOT + timedelta(minutes=30)),
    (NOW, NOW - timedelta(seconds=1)),
    (NOW, SLOT + timedelta(minutes=30)),
])
def test_slot_timebound_never_renews_or_backfills(before, after):
    ticks = iter((before, after))
    attempts = []
    with mock_client(lambda req: attempts.append(req) or httpx.Response(200, json=metadata())) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client, clock=lambda: next(ticks))
    assert len(attempts) == int(SLOT <= before < SLOT + timedelta(minutes=30))


def test_actual_scoped_guarded_entrypoint_can_only_prove_mock_metadata_and_still_holds(monkeypatch):
    for key, value in {
        **ENV, "JOBSIFT_SHARED_INDEX_GUARD": "true",
        "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED": "true",
        "JOBSIFT_PUBLICATION_REQUESTED": "false",
        "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": "false",
        "JOBSIFT_PUBLICATION_POLICY_B64": "must-not-read-private-policy",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(workflow.source_discovery, "utc_now", lambda: NOW)
    monkeypatch.setattr(workflow.source_discovery, "main", lambda: pytest.fail("no source CLI"))
    monkeypatch.setattr(workflow, "load_publication_grant", lambda *a, **k: pytest.fail("no grant claim"))
    attempts = []
    with mock_client(lambda req: attempts.append(req) or httpx.Response(200, json=metadata())) as client:
        with pytest.raises(ValueError, match="trusted scheduled authority unavailable"):
            workflow.run()  # Production invocation unchanged; no client.
        assert not attempts
        with pytest.raises(ValueError, match="account and transport authority unavailable"):
            workflow.run(metadata_client=client, metadata_workflow_id=WORKFLOW_ID)
        assert len(attempts) == 1


def test_unknown_transport_and_real_unqualified_client_never_retry():
    attempts = []

    def fail(request):
        attempts.append(request)
        raise httpx.ReadError("synthetic untrusted transport text", request=request)

    with mock_client(fail) as client, pytest.raises(ValueError, match="^shared quota hosted run authority unavailable$"):
        verify(client)
    assert len(attempts) == 1
    # Real transport cannot be used in this proof even with a valid context.
    with httpx.Client(trust_env=False) as client, pytest.raises(ValueError, match="hosted run authority unavailable"):
        verify(client)


def test_stream_without_length_stops_at_bound_and_closes():
    class Stream(httpx.SyncByteStream):
        def __init__(self):
            self.chunks = 0
            self.closed = False

        def __iter__(self):
            for _ in range(20):
                self.chunks += 1
                yield b" " * 8192

        def close(self):
            self.closed = True

    stream = Stream()
    with (
        mock_client(lambda _: httpx.Response(200, stream=stream, headers={"content-type": "application/json"})) as client,
        pytest.raises(ValueError, match="hosted run authority unavailable"),
    ):
        verify(client)
    assert stream.chunks == 9 and stream.closed
