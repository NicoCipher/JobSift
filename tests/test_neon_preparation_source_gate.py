"""Exact encrypted source archive provenance through synthetic GitHub metadata."""

from __future__ import annotations

import io
import zipfile
from dataclasses import asdict, replace
from datetime import timedelta
from hashlib import sha256

import httpx
import pytest
from test_neon_provider_backed_preparation_receipt import NOW, fixture

from job_scout import neon_preparation_source_gate as gate
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest
from job_scout.storage.shared_index_github_fixture import OWNER_ID


def _archive(name, payload, *, extra=False):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, payload)
        if extra:
            z.writestr("unapproved.txt", "invalid")
    return output.getvalue()


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "wrong_head",
        "wrong_actor",
        "wrong_job",
        "other_mode",
        "wrong_approval",
        "wrong_archive_digest",
        "wrong_inner",
        "expired",
        "wrong_artifact",
        "extra_member",
        "stale_run",
        "missing_digest",
        "contradictory_job",
        "duplicate_job_id",
        "artifact_outside_job",
    ],
)
def test_exact_source_artifact_gate(monkeypatch, case):
    scope, approval, _, _, _ = fixture("append_one")
    payload = b"synthetic encrypted source bytes"
    archive = _archive(
        gate._INNER_NAME if case != "wrong_inner" else "elsewhere.enc",
        payload,
        extra=case == "extra_member",
    )
    pin = gate.PreparationSourcePin(123, 456, 789, sha256(archive).hexdigest())
    approval = replace(approval, artifact_sha256=sha256(payload).hexdigest())
    scope = replace(
        scope,
        approval_sha256=_digest(asdict(approval)),
        source_artifact_sha256=approval.artifact_sha256,
        source_artifact_pin_sha256=_digest(asdict(pin)),
    )
    owner = {"id": OWNER_ID, "login": "NicoCipher"}
    repo = {"id": 1356268330, "full_name": "NicoCipher/JobSift", "owner": owner}
    run = {
        "id": approval.run_id,
        "workflow_id": pin.workflow_id,
        "run_attempt": 1,
        "path": gate._WORKFLOW,
        "head_branch": "main",
        "head_sha": approval.head_sha,
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "repository": repo,
        "head_repository": repo,
        "actor": owner,
        "triggering_actor": owner,
        "updated_at": (NOW - timedelta(minutes=1)).isoformat(),
    }
    jobs = {
        "total_count": 3,
        "jobs": [
            {
                "id": 1,
                "name": "first_journal_preflight",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "id": pin.job_id,
                "name": "first_journal_source",
                "status": "completed",
                "conclusion": "success",
                "started_at": (NOW - timedelta(minutes=4)).isoformat(),
                "completed_at": (NOW - timedelta(minutes=1)).isoformat(),
            },
            {"id": 2, "name": "review", "status": "completed", "conclusion": "skipped"},
        ],
    }
    reviews = [
        {
            "state": "approved",
            "user": owner,
            "environments": [{"id": gate._ENV_ID, "name": gate._ENVIRONMENT}],
        }
    ]
    artifact = {
        "id": pin.artifact_id,
        "name": gate._ARTIFACT_NAME,
        "expired": False,
        "digest": "sha256:" + pin.archive_sha256,
        "size_in_bytes": len(archive),
        "created_at": (NOW - timedelta(minutes=2)).isoformat(),
        "expires_at": (NOW + timedelta(hours=1)).isoformat(),
        "workflow_run": {
            "id": approval.run_id,
            "repository_id": 1356268330,
            "head_repository_id": 1356268330,
            "head_sha": approval.head_sha,
            "head_branch": "main",
        },
    }
    if case == "wrong_head":
        run["head_sha"] = "f" * 40
    elif case == "wrong_actor":
        run["actor"] = {"id": 123, "login": "other"}
    elif case == "wrong_job":
        jobs["jobs"][1]["id"] = 777
    elif case == "other_mode":
        jobs["jobs"][2]["conclusion"] = "success"
    elif case == "wrong_approval":
        reviews[0]["environments"][0]["id"] = 1
    elif case == "wrong_archive_digest":
        archive += b"changed"
    elif case == "expired":
        artifact["expired"] = True
    elif case == "wrong_artifact":
        artifact["workflow_run"]["id"] = 999
    elif case == "stale_run":
        run["updated_at"] = (NOW + timedelta(minutes=1)).isoformat()
    elif case == "missing_digest":
        artifact.pop("digest")
    elif case == "contradictory_job":
        jobs["jobs"][2]["status"] = "in_progress"
    elif case == "duplicate_job_id":
        jobs["jobs"][2]["id"] = pin.job_id
    elif case == "artifact_outside_job":
        artifact["created_at"] = (NOW - timedelta(minutes=5)).isoformat()
    paths = {
        f"/actions/runs/{approval.run_id}": run,
        f"/actions/runs/{approval.run_id}/attempts/1/jobs?per_page=100": jobs,
        f"/actions/runs/{approval.run_id}/approvals": reviews,
        f"/actions/artifacts/{pin.artifact_id}": artifact,
    }
    calls = []

    def api(client, token, method, path, **kwargs):
        assert method == "GET" and path.startswith(gate._REPO)
        assert kwargs["require_uncached"] is True
        calls.append(path)
        return paths[path.removeprefix(gate._REPO)]

    monkeypatch.setattr(gate, "_api", api)

    def deny(*args, **kwargs):
        pytest.fail("no network allowed")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
        if case == "valid":
            assert (
                gate.authenticate_preparation_source(
                    client,
                    "fixture-token",
                    scope=scope,
                    approval=approval,
                    pin=pin,
                    archive=archive,
                    clock=lambda: NOW,
                )
                == payload
            )
            assert len(calls) == 4
        else:
            with pytest.raises(ProviderPilotHeld):
                gate.authenticate_preparation_source(
                    client,
                    "fixture-token",
                    scope=scope,
                    approval=approval,
                    pin=pin,
                    archive=archive,
                    clock=lambda: NOW,
                )
            if case in {"wrong_archive_digest", "wrong_inner", "extra_member"}:
                assert not calls
