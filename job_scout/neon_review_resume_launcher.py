"""Exact resume-only protected host, disabled until separately approved."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx

from job_scout.managed_review_resume import RegisteredReviewResumeApproval, ResumeReviewApproval
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_preparation_owner_gate import PreparationHostPin
from job_scout.neon_provider_backed_pilot import _hold
from job_scout.neon_provider_pilot_launcher import _CA_FILE, _literal_dial, _now, _record
from job_scout.neon_review_resume_runtime import (
    OneUseResumeTagClaim,
    ResumeMarkerPin,
    ReviewResumeProviderScope,
    resume_provider_backed_review,
    verify_resume_owner_run,
)
from job_scout.storage.postgres_connect import connect_counted_resume_relay


def run_protected_resume(env, *, clock=_now):
    try:
        if (
            env.get("JOBSIFT_NEON_RESUME_ENABLED") != "true"
            or env.get("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        ):
            _hold()
        scope = _record(
            env.get("JOBSIFT_NEON_RESUME_SCOPE"),
            ReviewResumeProviderScope,
            ("approved_at", "deadline"),
        )
        raw_approval = env.get("JOBSIFT_NEON_RESUME_APPROVAL")
        if type(raw_approval) is not str or not 0 < len(raw_approval.encode()) <= 16_384:
            _hold()
        action = json.loads(raw_approval)["action"]
        if action == "resume_review_one":
            approval_model = ResumeReviewApproval
        elif action == "resume_registered_review_one":
            approval_model = RegisteredReviewResumeApproval
        else:
            _hold()
        # The existing exact schema and canonical JSON parser rejects unknown,
        # duplicate, malformed and mixed legacy/registered action records.
        approval = _record(raw_approval, approval_model, ("expires_at",))
        host_pin = _record(env.get("JOBSIFT_NEON_RESUME_HOST_PIN"), PreparationHostPin, ())
        marker_pin = _record(env.get("JOBSIFT_NEON_RESUME_MARKER_PIN"), ResumeMarkerPin, ())
        with httpx.Client(
            transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
        ) as github:
            authorize = verify_resume_owner_run(
                github, env, scope=scope, approval=approval, host=host_pin, clock=clock
            )
            if authorize(scope, approval) is not True:
                _hold()
            # Reuse only stable dedicated prep DB/meter/App identity, not
            # preparation/release action credentials or any source key.
            host = env.get("JOBSIFT_NEON_PREP_DB_HOST")
            if type(host) is not str:
                _hold()
            dial = _literal_dial(scope, host, env.get("JOBSIFT_NEON_PREP_UPSTREAM_IP"))
            claim = OneUseResumeTagClaim(
                client=github,
                env=env,
                pin=marker_pin,
                approval=approval,
                authorize=authorize,
                clock=clock,
            )

            def load_binding():
                return CountedDatabaseBinding(
                    RelayTarget(host, 5432),
                    env.get("JOBSIFT_NEON_PREP_DB_NAME"),
                    env.get("JOBSIFT_NEON_PREP_DB_ROLE"),
                    env.get("JOBSIFT_NEON_PREP_DATABASE_DSN"),
                    _CA_FILE,
                )

            with httpx.Client(
                transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
            ) as meter:
                return resume_provider_backed_review(
                    scope=scope,
                    approval=approval,
                    recipient=env.get("JOBSIFT_NEON_RESUME_RECEIPT_RECIPIENT"),
                    authorize=authorize,
                    consume_once=claim,
                    meter_client=meter,
                    meter_api_key=env.get("JOBSIFT_NEON_PREP_METER_KEY"),
                    load_binding=load_binding,
                    dial=dial,
                    driver=connect_counted_resume_relay,
                    clock=clock,
                )
    except Exception:  # noqa: BLE001 -- never expose private configuration or result.
        _hold()


def main():
    try:
        encrypted, counted = run_protected_resume(os.environ)
        if (
            type(encrypted) is not bytes
            or not encrypted
            or type(counted) is not int
            or counted <= 0
        ):
            _hold()
        output = Path(os.environ["RUNNER_TEMP"]) / "jobsift-review-active-control.enc"
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)
        print("One counted review profile activated; encrypted active control retained.")
        print("Counted transport bytes:", counted)
    except Exception:  # noqa: BLE001 -- no retry even after uncertain commit or receipt.
        print("Protected review activation held; no retry authorized.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
