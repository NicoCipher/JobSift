"""Protected continuity policy must hold; mock-only original-slot proof."""
from __future__ import annotations

import base64
import hashlib
import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_github_run_authority import ENV, NOW, SLOT, WORKFLOW_ID, metadata, mock_client

from job_scout import scoped_publication_workflow as workflow
from job_scout.publication_grant_policy import scheduled_slot_policy
from job_scout.shared_index_continuity import (
    IndependentContinuityEvidence,
    continuity_evidence_matches,
    load_continuity_policy,
)
from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE

EPOCH = "5ef56e02-009f-4bdf-8b4a-9c9aac3aabcf"
PROJECT = "synthetic-project-only"
BRANCH = "br-synthetic-root-only"
CREATED = datetime(2026, 10, 1, 0, tzinfo=UTC)
ACCOUNT_AT = SLOT + timedelta(minutes=1)
BASELINE_AT = SLOT + timedelta(minutes=3)
OBSERVED = SLOT + timedelta(minutes=4)
BASELINE_HASH = "a" * 64


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError("isolated continuity proof forbids sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def z(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def envelope(*, pending=False):
    begin, end = SLOT - timedelta(minutes=5), SLOT + timedelta(days=1)
    return {
        "version": "publication-preparation-continuity-v1",
        "publication": {
            "version": "publication-preparation-recurring-v1", "valid_from": z(begin), "valid_until": z(end),
            "client_id": "synthetic-client", "profile_id": "synthetic-profile", "destination_id": "synthetic-destination",
            "brief_sha256": "b"*64, "destination_sha256": "c"*64,
            "provider_boards": [["teamtailor", ["synthetic-board"]]], "max_requests": 2,
        },
        "continuity": {
            "version": "shared-index-continuity-v1", "mode": "hold", "namespace": SHARED_INDEX_QUOTA_SOURCE,
            "epoch": EPOCH, "valid_from": z(begin), "valid_until": z(end), "account_evidence_at": z(ACCOUNT_AT),
            "database": {"project_id": PROJECT, "branch_id": BRANCH, "root_created_at": z(CREATED), "last_reset_at": None},
            "pause_before": ["account", "key", "other_consumer", "database_restore", "database_import", "connection"],
            "all_source_modes_held": True,
            "baseline": {"status": "pending" if pending else "reconciled", "sha256": None if pending else BASELINE_HASH,
                         "reconciled_at": None if pending else z(BASELINE_AT)},
        },
    }


def encoded(policy):
    raw = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    return raw, hashlib.sha256(raw).hexdigest()


def evidence(digest):
    return IndependentContinuityEvidence(
        policy_digest=digest, namespace=SHARED_INDEX_QUOTA_SOURCE, epoch=EPOCH, project_id=PROJECT, branch_id=BRANCH,
        root_created_at=CREATED, last_reset_at=None, account_evidence_at=ACCOUNT_AT, baseline_sha256=BASELINE_HASH,
        baseline_reconciled_at=BASELINE_AT, observed_at=OBSERVED, original_slot_scope=scheduled_scope_id(SLOT),
        existing_account_owner_verified=True, existing_key_unchanged_verified=True, free_paid_off_verified=True,
        all_other_consumers_reconciled=True, connection_unchanged_verified=True, restore_and_import_unchanged_verified=True,
        prior_and_pending_charges_reconciled=True, other_source_charges_reconciled=True, all_source_modes_externally_paused=True,
        reserve_at_least_one_gb_verified=True,
    )


def test_strict_pinned_contract_pending_never_overridden():
    raw, digest = encoded(envelope(pending=True))
    policy = load_continuity_policy(raw, digest, now=NOW)
    assert policy.pending and not continuity_evidence_matches(policy, evidence(digest), now=NOW)
    # Legacy recurring parser cannot accidentally enable the new wrapper.
    with pytest.raises(ValueError):
        scheduled_slot_policy(raw, now=NOW)
    raw, digest = encoded(envelope())
    policy = load_continuity_policy(raw, digest, now=NOW)
    assert not policy.pending and continuity_evidence_matches(policy, evidence(digest), now=NOW)
    assert not continuity_evidence_matches(policy, None, now=NOW)
    # A digest is exact bytes, not a canonicalization of an edited payload.
    with pytest.raises(ValueError, match="continuity policy unavailable"):
        load_continuity_policy(raw + b" ", digest, now=NOW)
    assert PROJECT not in repr(policy) and BRANCH not in repr(policy)


@pytest.mark.parametrize("mutation", ["outer_unknown", "inner_unknown", "wrong_namespace", "wrong_mode", "bad_epoch", "wrong_pause",
    "duplicate_pause", "modes_active", "expired", "future_account", "future_reset", "baseline_unknown", "baseline_missing",
    "bad_branch", "future_reconciled", "oversize", "duplicate_json"])
def test_bad_policy_held(mutation):
    p = envelope()
    c = p["continuity"]
    if mutation == "outer_unknown":
        p["extra"] = True
    elif mutation == "inner_unknown":
        c["extra"] = True
    elif mutation == "wrong_namespace":
        c["namespace"] = "key-specific-namespace"
    elif mutation == "wrong_mode":
        c["mode"] = "active"
    elif mutation == "bad_epoch":
        c["epoch"] = "same-old-epoch"
    elif mutation == "wrong_pause":
        c["pause_before"].remove("database_import")
    elif mutation == "duplicate_pause":
        c["pause_before"][-1] = c["pause_before"][0]
    elif mutation == "modes_active":
        c["all_source_modes_held"] = False
    elif mutation == "expired":
        c["valid_until"] = z(NOW)
    elif mutation == "future_account":
        c["account_evidence_at"] = z(NOW+timedelta(seconds=1))
    elif mutation == "future_reset":
        c["database"]["last_reset_at"] = z(NOW+timedelta(seconds=1))
    elif mutation == "baseline_unknown":
        c["baseline"]["status"] = "unknown"
    elif mutation == "baseline_missing":
        c["baseline"]["sha256"] = None
    elif mutation == "bad_branch":
        c["database"]["branch_id"] = "another"
    elif mutation == "future_reconciled":
        c["baseline"]["reconciled_at"] = z(NOW+timedelta(seconds=1))
    raw, digest = encoded(p)
    if mutation == "oversize":
        raw += b" "*8192
    elif mutation == "duplicate_json":
        raw = raw.replace(b'"mode":"hold"', b'"mode":"hold","mode":"hold"')
    digest = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError, match="continuity policy unavailable"):
        load_continuity_policy(raw, digest, now=NOW)


@pytest.mark.parametrize("field,value", [
    ("policy_digest", "d"*64), ("namespace", "other"), ("epoch", str(uuid4())), ("project_id", "other"),
    ("branch_id", "br-other"), ("root_created_at", CREATED+timedelta(seconds=1)), ("last_reset_at", BASELINE_AT),
    ("account_evidence_at", ACCOUNT_AT+timedelta(seconds=1)), ("baseline_sha256", "d"*64),
    ("baseline_reconciled_at", BASELINE_AT+timedelta(seconds=1)), ("observed_at", NOW+timedelta(seconds=1)),
    ("observed_at", OBSERVED-timedelta(minutes=31)), ("original_slot_scope", "not-an-original-slot"),
    ("existing_account_owner_verified", False), ("existing_key_unchanged_verified", False), ("free_paid_off_verified", False),
    ("all_other_consumers_reconciled", False), ("connection_unchanged_verified", False), ("restore_and_import_unchanged_verified", False),
    ("prior_and_pending_charges_reconciled", False), ("other_source_charges_reconciled", False),
    ("all_source_modes_externally_paused", False), ("reserve_at_least_one_gb_verified", False),
    ("existing_account_owner_verified", 1),
])
def test_independent_proof_mismatch_never_matches(field, value):
    raw, digest = encoded(envelope())
    policy = load_continuity_policy(raw, digest, now=NOW)
    assert not continuity_evidence_matches(policy, replace(evidence(digest), **{field: value}), now=NOW)


def setup_workflow(monkeypatch, raw, digest):
    for key, value in {
        **ENV, "JOBSIFT_SHARED_INDEX_GUARD": "true", "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED": "true",
        "JOBSIFT_PUBLICATION_REQUESTED": "false", "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": "false",
        "JOBSIFT_PUBLICATION_POLICY_B64": base64.b64encode(raw).decode(), "JOBSIFT_PUBLICATION_POLICY_SHA256": digest,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(workflow.source_discovery, "utc_now", lambda: NOW)
    monkeypatch.setattr(workflow.source_discovery, "main", lambda: pytest.fail("no source CLI"))
    monkeypatch.setattr(workflow, "load_publication_grant", lambda *_a, **_k: pytest.fail("no grant claim"))
    monkeypatch.setattr(workflow.tempfile, "TemporaryDirectory", lambda *_a, **_k: pytest.fail("no policy file"))
    monkeypatch.setattr(workflow.source_discovery, "create_repository", lambda *_a, **_k: pytest.fail("no database connection"))


def test_guarded_actual_entrypoint_pending_and_missing_independent_proof_hold_before_metadata(monkeypatch):
    for pending in (True, False):
        raw, digest = encoded(envelope(pending=pending))
        setup_workflow(monkeypatch, raw, digest)
        with mock_client(lambda _: pytest.fail("no metadata GET")) as client, pytest.raises(ValueError, match="continuity evidence unavailable"):
            workflow.run(metadata_client=client, metadata_workflow_id=WORKFLOW_ID, continuity_evidence=evidence(digest) if pending else None)


def test_green_synthetic_contract_exact_original_slot_still_holds_no_claim(monkeypatch):
    raw, digest = encoded(envelope())
    setup_workflow(monkeypatch, raw, digest)
    calls = []
    with mock_client(lambda req: calls.append(req) or httpx.Response(200, json=metadata())) as client, pytest.raises(ValueError, match="account and transport authority unavailable"):
        workflow.run(metadata_client=client, metadata_workflow_id=WORKFLOW_ID, continuity_evidence=evidence(digest))
    assert len(calls) == 1  # exact synthetic own-run GET, no provider GET


def test_wrong_same_day_slot_and_inner_scope_cannot_reach_source(monkeypatch):
    raw, digest = encoded(envelope())
    setup_workflow(monkeypatch, raw, digest)
    with mock_client(lambda _: httpx.Response(200, json=metadata())) as client, pytest.raises(ValueError, match="continuity evidence unavailable"):
        workflow.run(metadata_client=client, metadata_workflow_id=WORKFLOW_ID,
                     continuity_evidence=replace(evidence(digest), original_slot_scope=scheduled_scope_id(SLOT-timedelta(hours=8))))
    raw_policy = envelope()
    raw_policy["publication"]["max_requests"] = 16
    raw, digest = encoded(raw_policy)
    setup_workflow(monkeypatch, raw, digest)
    with mock_client(lambda _: httpx.Response(200, json=metadata())) as client, pytest.raises(ValueError, match="recurring publication policy"):
        workflow.run(metadata_client=client, metadata_workflow_id=WORKFLOW_ID, continuity_evidence=evidence(digest))
