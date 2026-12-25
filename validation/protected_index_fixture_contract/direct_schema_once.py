"""Private direct one-shot source shape diagnostic, not a production issuer.

An authorized operator runs this separate local executable exactly once at the
external approval boundary. The flag does not itself establish approval.
It is fail-closed by default and has no scheduler, database or employer path.
"""
from __future__ import annotations

import argparse
import json
import os

import httpx

from validation.protected_index_fixture_contract.branch_schema_reader import (
    _observe_once,
    _report,
    schema_plan,
)

_STERILE_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
_SOURCES = ("pegel_schema", "yubhub_schema")


class _SingleAttempt(httpx.BaseTransport):
    def __init__(self, inner, url):
        self.inner = inner
        self.url = url
        self.attempts = 0

    def handle_request(self, request):
        if (self.attempts or request.method != "GET" or request.url != self.url
                or set(request.headers) != {"host", "accept", "accept-encoding"}
                or request.headers["accept"] != "application/json"
                or request.headers["accept-encoding"] != "identity"):
            raise httpx.RequestError("local source shape held", request=request)
        # Count/consume before any driver call. There is no retry, even when
        # transmission or response receipt is uncertain.
        self.attempts = 1
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


def _run_with_inner(plan, inner, mode):
    one = _SingleAttempt(inner, plan.url)
    result = None
    try:
        with httpx.Client(transport=one, trust_env=False, follow_redirects=False,
                          auth=None, timeout=15.0) as client:
            result = _observe_once(plan, client, mode=mode)
    except Exception:  # noqa: BLE001 - no raw transport details.
        if result is not None:
            return {**result, "status": "transport_cleanup_held"}
        return _report(plan, mode, "index_response_held", attempts=one.attempts)
    if result["index_requests"] != one.attempts:
        return _report(plan, mode, "attempt_identity_held", attempts=one.attempts)
    return result


def run_fixture(operation: str, inner):
    plan = schema_plan(operation)
    if type(inner) is not httpx.MockTransport:
        return _report(plan, "fixture_only", "authority_held")
    return _run_with_inner(plan, inner, "fixture_only")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Private one-shot keyless source shape diagnostic")
    parser.add_argument("--source", choices=_SOURCES, required=True)
    parser.add_argument("--execute-direct-one-shot", action="store_true")
    args = parser.parse_args(argv)
    plan = schema_plan(args.source)
    if not args.execute_direct_one_shot or dict(os.environ) != _STERILE_ENV:
        print(json.dumps(_report(plan, "held", "authority_held"), sort_keys=True))
        return 2
    # A separate, explicit owner/tool approval of this exact command is
    # required. No production entrypoint or fixture grant is widened.
    try:
        inner = httpx.HTTPTransport(verify=True, trust_env=False, retries=0,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0))
        result = _run_with_inner(plan, inner, "direct_shape_only")
    except Exception:  # noqa: BLE001 - no transport or provider details.
        result = _report(plan, "direct_shape_only", "transport_setup_held")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"partial_schema_observed", "empty_schema_observation"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
