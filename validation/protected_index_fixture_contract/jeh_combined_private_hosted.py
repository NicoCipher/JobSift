"""Temporary branch-only JEH schema evidence, ciphertext-only.

Requires separate exact one-use external authorization. A recipient input or
hosted context is not reusable authority. Never merge into main.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_private_coordinate_schema as codec

EARLIEST = datetime(2026, 12, 26, 8, tzinfo=UTC)  # 09:00 Lagos, exact temporary test day.
LATEST = datetime(2026, 12, 26, 23, tzinfo=UTC)
_PRIVATE_KEYS = {"PRIVATE_RECIPIENT", "RUNNER_TEMP"}


def preflight(env, *, now):
    schema.require(set(env) == hosted._KEYS | _PRIVATE_KEYS
                   and type(now) is datetime and now.tzinfo is UTC and EARLIEST <= now < LATEST)
    sterile = {key: value for key, value in env.items() if key not in _PRIVATE_KEYS}
    schema.require(hosted.preflight(sterile) is True)
    context = codec.Context(int(sterile["GITHUB_RUN_ID"]), 1, codec.BRANCH, sterile["EXPECTED_SHA"])
    recipient = env["PRIVATE_RECIPIENT"]
    codec.validate_recipient(recipient, context)
    directory = Path(env["RUNNER_TEMP"])
    schema.require(directory.is_absolute() and directory.resolve(strict=True) == directory
                   and directory.is_dir() and directory.stat().st_uid == os.getuid())
    output = directory / codec.ARTIFACT
    schema.require(not os.path.lexists(output))
    return sterile, context, recipient, output


def _run(env, *, feed_factory, mcp_factory, mode, clock=lambda: datetime.now(UTC)):
    sterile, context, recipient, output = preflight(env, now=clock())
    envelopes = []

    def capture(structured, retained):
        # Never throw across the transport accounting boundary. Retain the
        # confirmed aggregate if crypto or metadata is held; no raw output.
        try:
            schema.require(not envelopes)
            item = codec.observe_fields(structured, retained)
            if item is not None:
                envelopes.append(codec.seal_observation(recipient, item, context=context))
        except Exception:
            envelopes.clear()

    # The time and public-recipient/output validation happen before the feed
    # or MCP factories are invoked. Raw structure exists only in memory.
    report = hosted._run(sterile, feed_factory=feed_factory, mcp_factory=mcp_factory,
                         mode=mode, private_capture=capture)
    summary = {**report, "encrypted_artifact_ready": False}
    if (report.get("status") != "structured_observed"
            or report.get("coordinate_status") != "one_literal_candidate_and_listing_echo"
            or len(envelopes) != 1):
        return summary, 3
    created = False
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        with os.fdopen(fd, "wb") as handle:
            handle.write(envelopes.pop())
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        if created:
            try:
                output.unlink()
            except OSError:
                pass  # failed workflow never uploads the partial ciphertext
        return summary, 3
    return {**summary, "encrypted_artifact_ready": True}, 0


def main():
    try:
        preflight(os.environ, now=datetime.now(UTC))
    except Exception:
        print('{"status":"authority_held","index_requests":0,"mcp_requests":0,"employer_requests":0,"encrypted_artifact_ready":false,"retry_authorized":false}')
        return 2
    try:
        report, rc = _run(os.environ, feed_factory=hosted._direct, mcp_factory=hosted._direct,
                          mode="direct_shape_only")
        print(json.dumps(report, sort_keys=True), flush=True)
        return rc
    except Exception:
        print('{"status":"held","index_requests":null,"mcp_requests":null,"employer_requests":0,"encrypted_artifact_ready":false,"retry_authorized":false}', flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
