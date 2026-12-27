"""Protected one-use carrier. No DB, Sheet, index, credentials or delivery."""
from __future__ import annotations

import os
from pathlib import Path

import httpx

from job_scout.aledade_targeted_fixture import _run_bounded
from job_scout.private_delivery_evidence import validate_private_targeted_board_envelope, _context
from job_scout.private_link_report import validate_private_report_recipient

REF = "refs/heads/diagnostic/aledade-targeted-proof-once-dec27"
_REQUIRED = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "NicoCipher/JobSift",
    "GITHUB_REPOSITORY_ID": "1356268330",
    "GITHUB_REPOSITORY_OWNER": "NicoCipher",
    "GITHUB_REPOSITORY_OWNER_ID": "155632225",
    "GITHUB_ACTOR": "NicoCipher",
    "GITHUB_ACTOR_ID": "155632225",
    "TRIGGER_ACTOR": "NicoCipher",
    "GITHUB_REF": REF,
    "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + REF,
    "GITHUB_JOB": "proof",
    "GITHUB_RUN_ATTEMPT": "1",
}
_DYNAMIC = {"GITHUB_RUN_ID", "GITHUB_SHA", "GITHUB_WORKFLOW_SHA", "EXPECTED_SHA",
            "APPROVED_RUN_ID", "PRIVATE_RECIPIENT", "RUNNER_TEMP", "GITHUB_OUTPUT"}


def _scope(env):
    # Exact sterile child environment is supplied by workflow, not inherited.
    if (set(env) != set(_REQUIRED) | _DYNAMIC
            or any(env.get(k) != v for k, v in _REQUIRED.items())):
        raise ValueError("protected scope held")
    run_text = env["GITHUB_RUN_ID"]
    run_id = int(run_text)
    if str(run_id) != run_text or run_text != env["APPROVED_RUN_ID"]:
        raise ValueError("protected scope held")
    sha = env["GITHUB_SHA"]
    if sha != env["GITHUB_WORKFLOW_SHA"] or sha != env["EXPECTED_SHA"]:
        raise ValueError("protected scope held")
    _context(run_id, 1, sha)
    recipient = env["PRIVATE_RECIPIENT"]
    validate_private_report_recipient(recipient, run_id=run_id, attempt=1)
    return run_id, sha, recipient


def run_hosted(env):
    run_id, sha, recipient = _scope(env)
    directory = Path(env["RUNNER_TEMP"])
    output = directory / "targeted-board.enc"
    if (not directory.is_absolute() or not directory.is_dir() or directory.is_symlink()
            or output.exists() or output.is_symlink()):
        raise ValueError("protected output held")
    # Only successful exact guard creates a direct TLS transport. No ambient
    # proxy, client credentials, connection reuse or retry; transports remain
    # scoped to fixed one-board URLs inside the existing bounded proof.
    with httpx.HTTPTransport(verify=True, trust_env=False, retries=0, http1=True, http2=False,
                             limits=httpx.Limits(max_connections=1, max_keepalive_connections=0)) as transport:
        outcome = _run_bounded(transport, recipient=recipient, run_id=run_id, attempt=1, head_sha=sha)
    if (outcome.list_gets != 1 or type(outcome.detail_gets) is not int
            or type(outcome.form_gets) is not int
            or not 0 <= outcome.detail_gets <= 2 or not 0 <= outcome.form_gets <= 2
            or (outcome.raw_rows is not None and (type(outcome.raw_rows) is not int or outcome.raw_rows < 0))
            or (not outcome.held and (outcome.raw_rows is None or outcome.raw_rows > 50))
            or (outcome.detail_gets and (outcome.raw_rows is None or not outcome.detail_gets <= outcome.raw_rows <= 50))
            or (outcome.form_gets and not outcome.detail_gets)
            or (outcome.ciphertext is not None and (not outcome.form_gets or outcome.held))):
        raise ValueError("proof summary held")
    rows = 0
    if outcome.ciphertext is not None:
        if outcome.held:
            raise ValueError("proof held")
        validate_private_targeted_board_envelope(outcome.ciphertext, recipient,
                                                run_id=run_id, attempt=1, head_sha=sha)
        with output.open("xb") as handle:
            handle.write(outcome.ciphertext)
        rows = 1
        with open(env["GITHUB_OUTPUT"], "a") as handle:
            handle.write("sealed=true\n")
    # Only static aggregate counters; no source response, raw IDs, links or errors.
    print(f"list_gets: {outcome.list_gets}")
    print(f"raw_rows: {outcome.raw_rows if outcome.raw_rows is not None else 'unknown'}")
    print(f"detail_gets: {outcome.detail_gets}")
    print(f"form_gets: {outcome.form_gets}")
    print(f"private_rows: {rows}")
    print(f"status: {'held' if outcome.held else 'complete'}")
    return 3 if outcome.held else 0


def main():
    # Python may coerce LC_CTYPE under an otherwise intentionally empty env.
    env = dict(os.environ)
    if env.get("LC_CTYPE") == "C.UTF-8":
        del env["LC_CTYPE"]
    try:
        return run_hosted(env)
    except Exception:
        print("Bounded targeted proof held.")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
