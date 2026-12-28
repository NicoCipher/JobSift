"""Protected source-to-existing-counted-preparation launcher, default off.

No Sheet, release capability or new source query. A dedicated, independently
configured owner-approved environment and immutable one-use staging tag are
required. All inputs are exact separately reviewed protected records. The
encrypted source archive is transferred as a bounded opaque secret only for
this first one-time pilot; no redirect downloader or plaintext job transfer.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from job_scout.managed_candidate_preparation import ManagedCandidateApproval
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_preparation_owner_gate import PreparationHostPin, verify_preparation_owner_run
from job_scout.neon_preparation_source_gate import (
    _MAX_ARCHIVE_BYTES,
    PreparationSourcePin,
    authenticate_preparation_source,
)
from job_scout.neon_preparation_tag_claim import OneUsePreparationTagClaim, PreparationMarkerPin
from job_scout.neon_provider_backed_pilot import _hold
from job_scout.neon_provider_backed_preparation import (
    ProviderPreparationScope,
    prepare_provider_backed_candidate,
)
from job_scout.neon_provider_pilot_launcher import _CA_FILE, _literal_dial, _now, _record
from job_scout.private_link_report import _unb64
from job_scout.storage.postgres_connect import connect_counted_preparation_relay


def _source_archive(raw):
    if type(raw) is not str or not 0 < len(raw) <= ((_MAX_ARCHIVE_BYTES + 2) // 3) * 4:
        _hold()
    archive = base64.b64decode(raw, validate=True)
    if (
        not 0 < len(archive) <= _MAX_ARCHIVE_BYTES
        or base64.b64encode(archive).decode("ascii") != raw
    ):
        _hold()
    return archive


def run_protected_preparation(env, *, clock=_now):
    """Only the exact encrypted committed receipt and aggregate counted bytes leave the stage."""
    try:
        if (
            env.get("JOBSIFT_NEON_PREP_ENABLED") != "true"
            or env.get("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        ):
            _hold()
        scope = _record(
            env.get("JOBSIFT_NEON_PREP_SCOPE"),
            ProviderPreparationScope,
            ("approved_at", "deadline"),
        )
        approval = _record(env.get("JOBSIFT_NEON_PREP_APPROVAL"), ManagedCandidateApproval, ())
        host_pin = _record(env.get("JOBSIFT_NEON_PREP_HOST_PIN"), PreparationHostPin, ())
        source_pin = _record(env.get("JOBSIFT_NEON_PREP_SOURCE_PIN"), PreparationSourcePin, ())
        marker_pin = _record(env.get("JOBSIFT_NEON_PREP_MARKER_PIN"), PreparationMarkerPin, ())
        with httpx.Client(
            transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
        ) as github:
            authorize = verify_preparation_owner_run(
                github, env, scope=scope, approval=approval, host=host_pin, clock=clock
            )
            archive = _source_archive(env.get("JOBSIFT_NEON_PREP_SOURCE_ARCHIVE_B64"))
            envelope = authenticate_preparation_source(
                github,
                env.get("GITHUB_TOKEN"),
                scope=scope,
                approval=approval,
                pin=source_pin,
                archive=archive,
                clock=clock,
            )
            # No key or counted connection configuration before independent
            # owner/source validation. Source public identity is checked again
            # against the exact protected approval by the existing preparation.
            if authorize(scope, approval) is not True:
                _hold()
            source_key = X25519PrivateKey.from_private_bytes(
                _unb64(env.get("JOBSIFT_NEON_PREP_SOURCE_PRIVATE_KEY"), minimum=32, maximum=32)
            )
            recipient = env.get("JOBSIFT_NEON_PREP_RECEIPT_RECIPIENT")
            host = env.get("JOBSIFT_NEON_PREP_DB_HOST")
            if type(host) is not str:
                _hold()
            dial = _literal_dial(scope, host, env.get("JOBSIFT_NEON_PREP_UPSTREAM_IP"))
            consume_once = OneUsePreparationTagClaim(
                client=github,
                env=env,
                pin=marker_pin,
                approval=approval,
                authorize=authorize,
                clock=clock,
            )

            def load_binding():
                # Invoked only after the one-use claim and exact free/transfer
                # admission. No Google identity, secret or Sheets are loaded.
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
                return prepare_provider_backed_candidate(
                    scope=scope,
                    approval=approval,
                    envelope=envelope,
                    source_key=source_key,
                    receipt_recipient=recipient,
                    authorize=authorize,
                    consume_once=consume_once,
                    meter_client=meter,
                    meter_api_key=env.get("JOBSIFT_NEON_PREP_METER_KEY"),
                    load_binding=load_binding,
                    dial=dial,
                    driver=connect_counted_preparation_relay,
                    clock=clock,
                )
    except Exception:  # noqa: BLE001 -- private receipt/input details never logged.
        _hold()


def main():
    try:
        ciphertext, counted = run_protected_preparation(os.environ)
        if (
            type(ciphertext) is not bytes
            or not ciphertext
            or type(counted) is not int
            or counted <= 0
        ):
            _hold()
        # The protected runner's fixed path only; never print returned data.
        output = Path(os.environ["RUNNER_TEMP"]) / "jobsift-committed-preparation.enc"
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(ciphertext)
        print("One counted candidate preparation committed; encrypted receipt retained.")
        print("Counted transport bytes:", counted)
    except Exception:  # noqa: BLE001 -- no retries even on an uncertain output or commit.
        print("Provider-backed preparation held; no retry authorized.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
