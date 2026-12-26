"""Fixed prospective manual branch-only hosted JEH one-shot.

A separately approved external rolling-hour feed claim and separate MCP
allowance must precede the exact dispatch. Scope checks are not authority.
No secrets, private artifact, DB, sheets, employer lookup or retries.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx

from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_feed_once as feed
from validation.protected_index_fixture_contract.jeh_feed_transport import _STERILE_ENV

BRANCH = "refs/heads/diagnostic/jeh-feed-mcp-once-dec25"
WORKFLOW = "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + BRANCH
_KEYS = frozenset({
    "OPERATION", "ALLOW_GET_JOB", "EXPECTED_SHA", "GITHUB_ACTIONS", "GITHUB_EVENT_NAME",
    "GITHUB_REPOSITORY", "GITHUB_REPOSITORY_ID", "GITHUB_REF", "GITHUB_WORKFLOW_REF",
    "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "GITHUB_WORKFLOW_SHA", "GITHUB_RUN_ID",
}) | frozenset(_STERILE_ENV)
_SUCCESS = frozenset({"schema_observed", "structured_observed", "unstructured_observed"})


def preflight(env, *, standalone=False, tool_schema_only=False):
    sha, run = env.get("EXPECTED_SHA", ""), env.get("GITHUB_RUN_ID", "")
    schema.require(set(env) == _KEYS and all(env.get(k) == v for k, v in _STERILE_ENV.items())
                   and env["GITHUB_ACTIONS"] == "true" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
                   and env["GITHUB_REPOSITORY"] == "NicoCipher/JobSift"
                   and env["GITHUB_REPOSITORY_ID"] == "1356268330"
                   and env["GITHUB_REF"] == BRANCH and env["GITHUB_WORKFLOW_REF"] == WORKFLOW
                   and env["GITHUB_RUN_ATTEMPT"] == "1"
                   and re.fullmatch(r"[0-9a-f]{40}", sha) and sha != "0"*40
                   and env["GITHUB_SHA"] == sha == env["GITHUB_WORKFLOW_SHA"]
                   and re.fullmatch(r"[1-9][0-9]{0,18}", run))
    operation, allow = env["OPERATION"], env["ALLOW_GET_JOB"]
    schema.require(type(standalone) is bool and type(tool_schema_only) is bool and not (standalone and tool_schema_only)
                   and ((operation, allow) == ("standalone_tool_schema_only", "false") if tool_schema_only
                   else (operation, allow) == ("standalone_search_get_job", "true") if standalone
                   else (operation, allow) in {("schema_only", "false"), ("schema_and_get_job", "true")}))
    return operation in {"schema_and_get_job", "standalone_search_get_job"}


def _direct():
    # Own the exact verified TLS transport; no ambient proxy, auth, pool
    # fallback, redirects, retries, private key, or provider credentials.
    return httpx.HTTPTransport(verify=True, trust_env=False, retries=0,
                               limits=httpx.Limits(max_connections=1, max_keepalive_connections=0))


def _run(env, *, feed_factory, mcp_factory, mode, private_capture=None):
    call = preflight(env)
    with tempfile.TemporaryDirectory(prefix="jeh-combined-", dir="/tmp") as directory:
        path = Path(directory)
        now = datetime.now(UTC)
        claim = {
            "version": "jeh-one-shot-feed-v1", "feed": feed.FEED,
            "claim_id": str(uuid4()), "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
        }
        fd = os.open(path / feed.CLAIM_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(claim).encode("ascii"))
        result = schema._combined(feed_factory=feed_factory, mcp_factory=mcp_factory,
                                  claim_dir=path, now=now, mode=mode, call_get_job=call,
                                  private_capture=private_capture)
        # The published feed's old private output is intentionally unused.
        schema.require(not (path / feed.RETAINED_FILE).exists())
    return {**result, "operation": env["OPERATION"], "maximum_index_requests": 1,
            "maximum_mcp_requests": 5 if call else 4, "mcp_response_byte_cap": schema.BODY_CAP,
            "delivery_authorized": False, "retry_authorized": False}


def main():
    try:
        preflight(os.environ)
    except Exception:
        print('{"status":"authority_held","index_requests":0,"mcp_requests":0,'
              '"employer_requests":0,"retry_authorized":false}')
        return 2
    try:
        result = _run(os.environ, feed_factory=_direct, mcp_factory=_direct, mode="direct_shape_only")
        print(json.dumps(result, sort_keys=True), flush=True)
        return 0 if result["status"] in _SUCCESS else 3
    except Exception:
        print('{"status":"held","index_requests":null,"mcp_requests":null,'
              '"employer_requests":0,"retry_authorized":false}', flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
