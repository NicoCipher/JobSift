"""Branch-only, one-shot role-first MCP observation. No feeds or employers.

Separately approved fixed source scope only, with exact producer SHA, first
attempt, recipient-only ciphertext, and zero raw public content.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from validation.protected_index_fixture_contract import jeh_combined_hosted as hosted
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_private_coordinate_schema as codec
from validation.protected_index_fixture_contract.jeh_combined_private_hosted import EARLIEST, LATEST

OPERATION = "standalone_search_get_job"
_PRIVATE_KEYS = {"PRIVATE_RECIPIENT", "RUNNER_TEMP"}


def preflight(env, *, now):
    schema.require(set(env) == hosted._KEYS | _PRIVATE_KEYS
                   and type(now) is datetime and now.tzinfo is UTC and EARLIEST <= now < LATEST)
    sterile = {key: value for key, value in env.items() if key not in _PRIVATE_KEYS}
    schema.require(hosted.preflight(sterile, standalone=True) is True)
    context = codec.Context(int(sterile["GITHUB_RUN_ID"]), 1, codec.BRANCH, sterile["EXPECTED_SHA"], OPERATION)
    recipient = env["PRIVATE_RECIPIENT"]
    codec.validate_recipient(recipient, context)
    directory = Path(env["RUNNER_TEMP"])
    schema.require(directory.is_absolute() and directory.resolve(strict=True) == directory
                   and directory.is_dir() and directory.stat().st_uid == os.getuid())
    output = directory / codec.ARTIFACT
    schema.require(not os.path.lexists(output))
    return context, recipient, output


def _run(env, *, mcp_factory, clock=lambda: datetime.now(UTC)):
    context, recipient, output = preflight(env, now=clock())
    envelopes = []

    def capture(structured, retained):
        try:
            schema.require(not envelopes)
            item = codec.observe_fields(structured, retained, operation=OPERATION)
            if item is not None:
                envelopes.append(codec.seal_observation(recipient, item, context=context))
        except Exception:
            envelopes.clear()

    contract = schema._probe(mcp_factory(), retained=None, call_get_job=True,
                             private_capture=capture, standalone=True)
    summary = {**contract.summary(), "operation":OPERATION,"index_requests":0,
               "maximum_index_requests":0,"maximum_mcp_requests":6,"maximum_search_records":schema.SEARCH_CAP,
               "mcp_response_byte_cap":schema.BODY_CAP,"mcp_total_body_byte_cap":6*schema.BODY_CAP,
               "encrypted_artifact_ready":False}
    if (contract.status != "structured_observed" or contract.get_job_requests != 1
            or contract.search_requests != 1 or contract.coordinate_status != "one_literal_candidate_and_listing_echo"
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
            try: output.unlink()
            except OSError: pass
        return summary, 3
    return {**summary,"encrypted_artifact_ready":True},0


def main():
    try:
        preflight(os.environ, now=datetime.now(UTC))
    except Exception:
        print('{"status":"authority_held","index_requests":0,"mcp_requests":0,"employer_requests":0,"encrypted_artifact_ready":false,"retry_authorized":false}')
        return 2
    try:
        report,rc=_run(os.environ,mcp_factory=hosted._direct)
        print(json.dumps(report,sort_keys=True),flush=True)
        return rc
    except Exception:
        print('{"status":"held","index_requests":0,"mcp_requests":null,"employer_requests":0,"encrypted_artifact_ready":false,"retry_authorized":false}',flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
