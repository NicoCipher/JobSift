"""Private, one-use hosted invocation of the ordinary source-discovery CLI."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx

from job_scout import source_discovery
from job_scout.github_run_authority import verify_server_created_slot
from job_scout.headcountlabs import is_enabled, resolve_api_key, shared_index_guard_requested
from job_scout.operator_transport import transport_key
from job_scout.publication_grant_policy import (
    load_publication_grant,
    load_publication_grant_bytes,
    scheduled_slot_policy,
)
from job_scout.shared_index_continuity import (
    IndependentContinuityEvidence,
    continuity_evidence_matches,
    load_continuity_policy,
)


def _take_pinned_policy() -> tuple[bytes, str]:
    # Secrets are supplied only to this step. Exact private bytes never enter
    # a shell expression, command line, public input or report directory.
    encoded = os.environ.pop("JOBSIFT_PUBLICATION_POLICY_B64", "")
    digest = os.environ.pop("JOBSIFT_PUBLICATION_POLICY_SHA256", "")
    if not 1 <= len(encoded) <= 10924:
        raise ValueError("scoped publication policy missing")
    raw = base64.b64decode(encoded, validate=True)
    if (
        not 1 <= len(raw) <= 8192
        or base64.b64encode(raw).decode("ascii") != encoded
        or hashlib.sha256(raw).hexdigest() != digest
    ):
        raise ValueError("scoped publication policy digest mismatch")

    return raw, digest


def run(*, metadata_client: httpx.Client | None = None, metadata_workflow_id: int | None = None,
        continuity_evidence: IndependentContinuityEvidence | None = None) -> None:
    if shared_index_guard_requested():
        # Only explicitly injected mock metadata proof is available. Even a
        # validated server-created slot cannot establish the missing account,
        # restore, response or production transport proof. No claim or fallback.
        if (metadata_client is not None and metadata_workflow_id is not None
                and os.getenv("JOBSIFT_SHARED_INDEX_GUARD") == "true"
                and os.getenv("JOBSIFT_SCHEDULED_PUBLICATION_ENABLED") == "true"
                and os.getenv("JOBSIFT_PUBLICATION_REQUESTED") == "false"
                and os.getenv("JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED") == "false"):
            # Existing protected policy bytes only; no new secret/setting.
            # Pending, absent or unverified continuity holds before even the
            # mock metadata request and never claims a publication grant.
            try:
                raw, digest = _take_pinned_policy()
                policy = load_continuity_policy(raw, digest, now=source_discovery.utc_now())
            except (ValueError, TypeError):
                raise ValueError("shared quota continuity policy unavailable") from None
            if not continuity_evidence_matches(policy, continuity_evidence, now=source_discovery.utc_now()):
                raise ValueError("shared quota continuity evidence unavailable")
            slot = verify_server_created_slot(
                env=os.environ, expected_workflow_id=metadata_workflow_id,
                client=metadata_client, clock=source_discovery.utc_now,
            )
            if (not continuity_evidence_matches(policy, continuity_evidence, now=source_discovery.utc_now())
                    or continuity_evidence.original_slot_scope != slot.scope_id):
                raise ValueError("shared quota continuity evidence unavailable")
            # The existing strict recurring parser is invoked only with the
            # immutable mock server-created original slot, never wall clock.
            try:
                derived_raw = scheduled_slot_policy(policy.recurring, now=slot.slot)
                derived = json.loads(derived_raw)
                if derived.get("grant_id") != slot.grant_id:
                    raise ValueError
                # Validate all ordinary nested publication restrictions using
                # the identical pure file-loader parser, without writing a
                # temporary policy or constructing/connecting a repository.
                load_publication_grant_bytes(
                    derived_raw, hashlib.sha256(derived_raw).hexdigest(),
                    database=Path("unused-isolated-continuity"), output=Path("unused-isolated-continuity"),
                    client_id=derived["client_id"], profile_id=derived["profile_id"], now=source_discovery.utc_now(),
                )
            except (ValueError, TypeError, KeyError):
                raise ValueError("shared quota recurring publication policy unavailable") from None
            # No live account/restore witness or controlled transport adapter
            # exists. Even matching synthetic evidence is a hold, not consent.
            raise ValueError("shared quota account and transport authority unavailable")
        raise ValueError("shared quota trusted scheduled authority unavailable")
    # Both modes require pinned private authority; a workflow boolean alone
    # is not authority. Scheduled mode uses the ordinary existing cron and
    # charges exactly one durable slot reservation before any requests.
    scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    authorized_event = (
        scheduled and os.getenv("JOBSIFT_SCHEDULED_PUBLICATION_ENABLED") == "true"
        and os.getenv("JOBSIFT_PUBLICATION_REQUESTED") == "false"
        and os.getenv("JOBSIFT_DISCOVERY_CRON") == "43 0,8,16 * * *"
    ) or (
        os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("JOBSIFT_PUBLICATION_REQUESTED") == "true"
    )
    if (
        not authorized_event
        or os.getenv("GITHUB_REF") != "refs/heads/main"
        or os.getenv("GITHUB_RUN_ATTEMPT") != "1"
        or os.getenv("JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED") != "false"
        or not is_enabled()
        or not resolve_api_key()
        or transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "")) is None
        or os.getenv("JOBSIFT_PERSISTENCE_BACKEND") != "postgres"
        or not os.getenv("NEON_DATABASE_URL")
        or not os.getenv("RUNNER_TEMP")
        or not os.getenv("JOBSIFT_DATABASE")
    ):
        raise ValueError("scoped publication not authorized")

    raw, digest = _take_pinned_policy()

    if scheduled:
        raw = scheduled_slot_policy(raw, now=source_discovery.utc_now())
        digest = hashlib.sha256(raw).hexdigest()

    # Only the CLI's existing validator interprets permission-bearing fields;
    # this minimal extraction supplies the explicit scope arguments privately.
    scope = json.loads(raw)
    if not isinstance(scope, dict):
        raise TypeError("scoped publication policy invalid")
    client_id, profile_id = scope.get("client_id"), scope.get("profile_id")
    if not isinstance(client_id, str) or not isinstance(profile_id, str):
        raise TypeError("scoped publication scope invalid")

    database = Path(os.environ["JOBSIFT_DATABASE"])
    output = Path("source-discovery-result/report.json")
    with tempfile.TemporaryDirectory(prefix="jobsift-publication-", dir=os.environ["RUNNER_TEMP"]) as tmp:
        policy = Path(tmp) / "policy.json"
        with os.fdopen(os.open(policy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(raw)
        grant = load_publication_grant(
            policy, digest, database=database, output=output, client_id=client_id,
            profile_id=profile_id, now=source_discovery.utc_now(),
        )
        # Invoke the same CLI parser/registration/atomic reservation/prepare
        # path in-process. No secret values or scope arguments on shell argv.
        argv = [
            "source_discovery", "run", "--database", str(database),
            "--base-registry", "config/source_registries/production_active_v1.json",
            "--max-health-checks", "300", "--admission-max-age-hours", "48",
            "--output", str(output), "--enable-headcountlabs",
            f"--private-deferred-review-client={client_id}",
            f"--private-deferred-review-profile={profile_id}",
            "--publication-preparation-policy", str(policy),
            "--publication-preparation-sha256", digest,
        ]
        if any(provider == "ashby" for provider, _boards in grant.provider_boards):
            # Explicit policy scope only. The CLI still independently checks
            # the existing registered/preapproved board authority.
            argv.append("--enable-ashby-board-review")
        prior = sys.argv
        try:
            sys.argv = argv
            source_discovery.main()
        finally:
            sys.argv = prior


def main() -> None:
    # Even unexpected exceptions cannot print private input, derived scope,
    # parser argv or provider credentials. The ordinary count-only report is
    # written by source_discovery itself and handled by the existing workflow.
    try:
        with (
            open(os.devnull, "w", encoding="utf-8") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            run()
    except (Exception, SystemExit):  # noqa: BLE001 - redact all failures at private trust boundary
        raise SystemExit("Scoped publication preparation rejected or failed; no fallback run.") from None
    print("Scoped publication preparation completed; inspect the coverage report.")


if __name__ == "__main__":
    main()
