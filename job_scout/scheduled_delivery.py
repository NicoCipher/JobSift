"""Owner-signed recurring policy for the existing direct native operation.

Only the protected main schedule has the owner verification key and private
policy. Neither the pilot receipt nor a workflow input can authorize delivery.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from job_scout.index_recurring_run_scope import WORKFLOW, verify_recurring_run
from job_scout.neon_counted_connector import CountedDatabaseBinding
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_github_journal_transport import _bad_constant, _unique
from job_scout.neon_pilot_tag_claim import OneUsePilotTagClaim, _verify_tag_rule
from job_scout.neon_provider_backed_pilot import (
    DirectNativePilotApproval,
    HourAlreadyClaimed,
    ScheduledNativeScope,
    _digest,
    _direct_intent_valid,
    _hold,
    _release_counted,
    _scope_valid,
)
from job_scout.neon_provider_pilot_launcher import (
    _CA_FILE,
    _literal_dial,
    _validate_google_service_account,
)
from job_scout.storage.postgres_connect import connect_counted_provider_relay
from job_scout.strict_generation_scope import Binding
from job_scout.strict_release_guard import active_binding

_PATTERN = "refs/tags/jobsift-neon-hour-*"
_KEYS = {
    "purpose",
    "workflow",
    "head",
    "valid_from",
    "expires_at",
    "org_id",
    "project_id",
    "binding_sha256",
    "upstream_ip_sha256",
    "google_principal_sha256",
    "intent",
    "rules",
    "other_outstanding_bytes",
    "reconciled_before",
    "reconciled_used_bytes",
    "exclusive_budget",
}
_POLICY = "JOBSIFT_DELIVERY_POLICY"
_KEY = "JOBSIFT_DELIVERY_OWNER_PUBLIC_KEY"
_SIGNATURE = "JOBSIFT_DELIVERY_SIGNATURE"


def _project(env, run, now):
    raw = env[_POLICY].encode()
    if not 0 < len(raw) <= 32768:
        _hold()
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(env[_KEY]))
    key.verify(bytes.fromhex(env[_SIGNATURE]), raw)
    policy = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
    checkpoint = datetime.fromisoformat(policy["reconciled_before"])
    start = datetime.fromisoformat(policy["valid_from"])
    end = datetime.fromisoformat(policy["expires_at"])
    if (
        set(policy) != _KEYS
        or policy["purpose"] != "jobsift-scheduled-native-v1"
        or policy["workflow"] != WORKFLOW
        or policy["head"] != run.head
        or policy["exclusive_budget"] is not True
        or run.mode != "primary"
        or start.tzinfo is not UTC
        or end.tzinfo is not UTC
        or checkpoint.tzinfo is not UTC
        or not checkpoint <= start <= run.verified_at <= now < end
        or not run.original_hour <= now < run.original_hour + timedelta(hours=1)
    ):
        _hold()
    create, immutable = policy["rules"]
    for rule, creation in ((create, True), (immutable, False)):
        _verify_tag_rule(rule, rule_id=rule["id"], create=creation, pattern=_PATTERN)
        if not rule.get("updated_at"):
            _hold()
    if create["id"] == immutable["id"]:
        _hold()
    deadline = min(
        end,
        now + timedelta(minutes=8),
        run.original_hour + timedelta(hours=1) - timedelta(seconds=1),
    )
    approval = DirectNativePilotApproval(**policy["intent"], issued_at=now, expires_at=deadline)
    scope = ScheduledNativeScope(
        policy["org_id"],
        policy["project_id"],
        str(run.run_id),
        run.head,
        hashlib.sha256(raw).hexdigest(),
        _digest(asdict(approval)),
        policy["binding_sha256"],
        now,
        deadline,
        1_000_000,
        policy["upstream_ip_sha256"],
        policy["google_principal_sha256"],
        run.original_hour,
        policy["other_outstanding_bytes"],
        checkpoint,
        policy["reconciled_used_bytes"],
    )
    if not _scope_valid(scope, now):
        _hold()
    return scope, approval, (create, immutable)


class _HourClaim(OneUsePilotTagClaim):
    def __init__(self, *, rules, **kwargs):
        self._signed_rules = rules
        super().__init__(
            creation_rule_id=rules[0]["id"], immutable_rule_id=rules[1]["id"], **kwargs
        )

    def _tag_policy(self, scope, now):
        if type(scope) is not ScheduledNativeScope or not _scope_valid(scope, now):
            _hold()
        return (
            _PATTERN[:-1] + scope.original_hour.strftime("%Y%m%dT%HZ"),
            _PATTERN,
            self._signed_rules,
        )


def _now():
    return datetime.now(UTC)


def _client():
    return httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False)


def run_scheduled(env, *, clock=_now):
    if (
        env.get("JOBSIFT_SCHEDULED_DELIVERY") != "true"
        or env.get("GITHUB_EVENT_NAME") != "schedule"
        or env.get("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
        or env.get("GITHUB_SHA") != env.get("JOBSIFT_DELIVERY_HEAD")
        or not all(env.get(name) for name in (_KEY, _SIGNATURE, _POLICY))
    ):
        _hold()
    with _client() as github, _client() as meter, tempfile.TemporaryDirectory() as scratch:
        run = verify_recurring_run(github, env, now=clock())
        pins = {
            name: env[name]
            for name in (
                _KEY,
                _SIGNATURE,
                _POLICY,
                "JOBSIFT_SCHEDULED_DELIVERY",
                "JOBSIFT_NEON_TRANSFER_GUARD",
                "JOBSIFT_DELIVERY_HEAD",
                "GITHUB_RUN_ID",
                "GITHUB_SHA",
            )
        }
        scope, approval, rules = _project(env, run, clock())
        binding = Binding(
            approval.client_id,
            approval.destination_id,
            approval.plan_id,
            "file",
            approval.brief_revision_id,
            approval.brief_sha256,
        )
        if active_binding() != binding or not _direct_intent_valid(scope, approval, clock()):
            _hold()

        def authorize(actual, intent):
            return (
                actual == scope
                and intent == approval
                and _scope_valid(scope, clock())
                and all(env.get(k) == v for k, v in pins.items())
                and active_binding() == binding
            )

        claim = _HourClaim(
            rules=rules, client=github, env=env, approval=approval, authorize=authorize, clock=clock
        )
        host = env["JOBSIFT_DELIVERY_DB_HOST"]
        dial = _literal_dial(scope, host, env["JOBSIFT_DELIVERY_UPSTREAM_IP"])
        previous = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")

        def load_binding():
            raw = env["JOBSIFT_DELIVERY_GOOGLE_JSON"]
            _validate_google_service_account(raw, scope)
            path = Path(scratch) / "google.json"
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as stream:
                stream.write(raw)
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(path)
            return CountedDatabaseBinding(
                RelayTarget(host, 5432),
                "jobsift",
                "jobsift_owner",
                env["JOBSIFT_DELIVERY_DSN"],
                _CA_FILE,
            )

        try:
            return _release_counted(
                scope=scope,
                approval=approval,
                prepared_evidence=None,
                clock=clock,
                authorize=authorize,
                consume_once=claim,
                meter_client=meter,
                meter_api_key=env["JOBSIFT_DELIVERY_METER_KEY"],
                load_binding=load_binding,
                dial=dial,
                driver=connect_counted_provider_relay,
            )
        finally:
            if previous is None:
                os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
            else:
                os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = previous


if __name__ == "__main__":
    try:
        result = run_scheduled(os.environ)
        print(
            json.dumps(
                {
                    k: result[k]
                    for k in (
                        "confirmed_rows",
                        "append_attempts",
                        "replay_appends",
                        "employer_requests",
                        "counted_transport_bytes",
                        "provider_reported_transfer_bytes",
                    )
                }
            )
        )
    except HourAlreadyClaimed:
        print("Skipped previously claimed UTC hour. No delivery attempted by this run.")
    except Exception:  # noqa: BLE001 - keep private provider details out of logs.
        raise SystemExit(
            "Scheduled delivery held. Check protected configuration and journal."
        ) from None
