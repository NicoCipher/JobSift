"""Distinct counted activation of one existing paused test review profile.

No new client, source, Sheet operation or release authority. Shared physical
preparation environment/stable credentials, but exact resume-only workflow,
owner approval, scope, recipient and immutable one-use marker.
"""

from __future__ import annotations

import hashlib
import math
import os
import stat
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.headcount_hourly_session import _direct_client
from job_scout.managed_review_resume import (
    ActivateVerifiedAutomaticApproval,
    RegisteredReviewResumeApproval,
    ResumeReviewApproval,
    ResumeReviewReceipt,
    _valid,
    activate_verified_automatic_one,
    resume_registered_review_one,
    resume_review_one,
)
from job_scout.neon_counted_connector import CountedDatabaseBinding, _CountedNativeTransport
from job_scout.neon_preparation_owner_gate import _verify_same_environment_run
from job_scout.neon_preparation_tag_claim import (
    AUTOMATIC_ACTIVATION_TAG,
    RESUME_TAG,
    _consume_fixed_marker,
    _reviewed_rule,
    _time,
)
from job_scout.neon_project_meter import (
    ProjectTransferObservation,
    read_free_plan_observation,
    read_project_transfer_observation,
)
from job_scout.neon_provider_backed_pilot import (
    _PILOT_END,
    _PROVIDER_CAP,
    PILOT_MARGIN_BYTES,
    _binding_digest,
    _digest,
    _free_plan_valid,
    _hold,
    _observation_digest,
    _utc,
)
from job_scout.neon_transfer_budget import (
    TRANSFER_LIMIT_BYTES,
    TransferEvidence,
    _hex,
    transfer_admission,
)
from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _derive,
    _json,
    _parse,
    _unb64,
    recipient_public_key,
    validate_private_report_recipient,
)
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession

WORKFLOW = ".github/workflows/neon-provider-backed-resume.yml"
PREFIX = "JOBSIFT_NEON_RESUME"
AUTOMATIC_PREFIX = "JOBSIFT_NEON_AUTO_ACTIVATE"
_MAX_RESUME_BYTES = 1_000_000


@dataclass(frozen=True, repr=False)
class ReviewResumeProviderScope:
    org_id: str
    project_id: str
    stage_run_id: str
    stage_head_sha: str
    approval_sha256: str
    host_pin_sha256: str
    marker_pin_sha256: str
    recipient_sha256: str
    binding_sha256: str
    upstream_ip_sha256: str
    approved_at: datetime
    deadline: datetime
    max_bytes: int


@dataclass(frozen=True, repr=False)
class ResolvedReviewResumeProviderScope:
    org_id: str
    project_id: str
    stage_run_id: str
    stage_head_sha: str
    approval_sha256: str
    host_pin_sha256: str
    marker_pin_sha256: str
    recipient_sha256: str
    binding_identity_sha256: str
    resolution_policy_sha256: str
    approved_at: datetime
    deadline: datetime
    max_bytes: int


@dataclass(frozen=True, repr=False)
class AutomaticActivationProviderScope(ResolvedReviewResumeProviderScope):
    """A distinct, separately approved automatic action; never Review authority."""

    action: str
    # Owner-pinned independently reconciled current-period resource evidence;
    # fresh project metadata alone is not complete outstanding-transfer proof.
    resource_observed_at: datetime
    resource_metadata_updated_at: datetime
    resource_used_bytes: int
    outstanding_reserved_bytes: int
    resource_reconciliation_sha256: str
    outstanding_reconciled: bool
    sole_project_consumer_confirmed: bool
    resource_telemetry_confirmed: bool
    resource_account_scope_confirmed: bool


@dataclass(frozen=True, repr=False)
class ResumeMarkerPin:
    creation_rule_id: int
    creation_updated_at: str
    immutable_rule_id: int
    immutable_updated_at: str
    owner_verified_exact_bypass: bool
    captured_at: str
    creation_review_sha256: str
    immutable_review_sha256: str


@dataclass(frozen=True, repr=False)
class ConsumedResume:
    scope: ReviewResumeProviderScope | ResolvedReviewResumeProviderScope
    observation_sha256: str
    consumed_at: datetime
    reservation_id: str


@dataclass(frozen=True, repr=False)
class ConsumedAutomaticActivation(ConsumedResume):
    scope: AutomaticActivationProviderScope


def _automatic_resolution_policy_sha256(binding_identity_sha256,*,queue_window=False):
    policy={"version":"automatic-activation-direct-neon-hosted-system-ca-v1",
        "binding_identity_sha256":binding_identity_sha256,
        "policy":"system-dns-once-global-tcp-exact-tls-host"}
    if queue_window is True:
        policy.update(version="automatic-activation-direct-neon-hosted-system-ca-v2",
            owner_queue_window_minutes=10)
    return _digest(policy)


def _automatic_window(scope):
    if type(scope) is not AutomaticActivationProviderScope or scope.action!="activate_verified_automatic_one":
        return None
    if scope.resolution_policy_sha256==_automatic_resolution_policy_sha256(scope.binding_identity_sha256):
        return timedelta(minutes=5)
    if scope.resolution_policy_sha256==_automatic_resolution_policy_sha256(scope.binding_identity_sha256,queue_window=True):
        return timedelta(minutes=10)
    return None


def _resolution_policy_sha256(binding_identity_sha256, *, queue_window=False):
    data = {
        "version": "resume-direct-neon-hosted-system-ca-v1",
        "binding_identity_sha256": binding_identity_sha256,
        "policy": "system-dns-once-global-tcp-exact-tls-host",
    }
    if queue_window is True:
        # New explicit digest version. Previously issued five-minute scopes
        # cannot acquire a longer window by being replayed or reinterpreted.
        data.update(version="resume-direct-neon-hosted-system-ca-v2", owner_queue_window_minutes=10)
    return _digest(data)


def _review_window(scope):
    if type(scope) is ReviewResumeProviderScope:
        return timedelta(minutes=5)
    if type(scope) is ResolvedReviewResumeProviderScope:
        if scope.resolution_policy_sha256 == _resolution_policy_sha256(scope.binding_identity_sha256):
            return timedelta(minutes=5)
        if scope.resolution_policy_sha256 == _resolution_policy_sha256(scope.binding_identity_sha256, queue_window=True):
            return timedelta(minutes=10)
    return None


_HOSTED_CA_FILE = "/etc/ssl/certs/ca-certificates.crt"


def _binding_identity_digest(binding):
    """Explicit hosted-system-CA policy; no caller-specified trust store."""
    if type(binding) is not CountedDatabaseBinding or binding.ca_file != _HOSTED_CA_FILE:
        _hold()
    binding.driver_parameters()  # strict DSN shape and exact target/role/database
    return _digest(
        {
            "version": "review-resume-hosted-system-ca-v1",
            "target": asdict(binding.target),
            "database": binding.database,
            "role": binding.role,
            "ca_file": _HOSTED_CA_FILE,
        }
    )


def _trusted_system_ca_digest(binding):
    _binding_identity_digest(binding)
    path = Path(_HOSTED_CA_FILE)
    # Trusted hosted runner trust store; ensure it is not a mutable user file
    # or a symlink. Retain the actual byte hash within this run, not a guess
    # from a different runner image.
    for node in (path, *path.parents):
        st = node.lstat()
        valid_type = stat.S_ISREG(st.st_mode) if node == path else stat.S_ISDIR(st.st_mode)
        if not valid_type or st.st_uid != 0 or st.st_mode & 0o022:
            _hold()
        if node == path and not 0 < st.st_size <= 2_000_000:
            _hold()
    return _binding_digest(binding)


def _scope_valid(scope, now):
    resolved = type(scope) is ResolvedReviewResumeProviderScope
    if not resolved and type(scope) is not ReviewResumeProviderScope:
        return False
    return _scope_fields_valid(scope,now,resolved=resolved,window=_review_window(scope))


def _automatic_transfer_eligible(scope,now,*,meter_used=None):
    window=_automatic_window(scope)
    if (window is None or not _utc(scope.resource_observed_at) or not _utc(scope.resource_metadata_updated_at)
            or not _utc(now) or not scope.approved_at-timedelta(minutes=5)<=scope.resource_observed_at<=scope.approved_at
            or not timedelta(0)<=now-scope.resource_observed_at<=window
            or not _hex(scope.resource_reconciliation_sha256,64)
            or type(scope.resource_used_bytes) is not int or scope.resource_used_bytes<0
            or type(scope.outstanding_reserved_bytes) is not int or scope.outstanding_reserved_bytes<0
            or meter_used is not None and (type(meter_used) is not int or meter_used<0)):
        return False
    # This record is externally reconciled and owner-pinned; neither its
    # flags nor its commitment are inferred from the fresh project metadata.
    evidence=TransferEvidence(scope.org_id,scope.project_id,datetime(2026,12,1,tzinfo=UTC),_PILOT_END,
        scope.resource_observed_at,scope.resource_metadata_updated_at,scope.resource_telemetry_confirmed,
        scope.resource_account_scope_confirmed,scope.outstanding_reconciled,scope.sole_project_consumer_confirmed,
        TRANSFER_LIMIT_BYTES,max(scope.resource_used_bytes,meter_used if meter_used is not None else 0),
        scope.outstanding_reserved_bytes)
    return transfer_admission(evidence,expected_org_id=scope.org_id,expected_project_id=scope.project_id,
        now=now,operation_ceiling_bytes=scope.max_bytes+PILOT_MARGIN_BYTES,
        operation_deadline=scope.deadline)=="eligible_for_reservation"


def _automatic_scope_valid(scope,now):
    if type(scope) is not AutomaticActivationProviderScope:
        return False
    return (_scope_fields_valid(scope,now,resolved=True,window=_automatic_window(scope))
        and _automatic_transfer_eligible(scope,now))


def _scope_fields_valid(scope,now,*,resolved,window):
    if window is None:
        return False
    return (
        _utc(now)
        and _utc(scope.approved_at)
        and _utc(scope.deadline)
        and datetime(2026, 12, 27, 19, 47, 27, tzinfo=UTC)
        <= scope.approved_at
        <= now
        < scope.deadline
        < _PILOT_END
        and scope.deadline <= scope.approved_at + window
        and type(scope.org_id) is str
        and bool(scope.org_id)
        and scope.org_id == scope.org_id.strip()
        and scope.project_id == "withered-sound-28731894"
        and type(scope.stage_run_id) is str
        and scope.stage_run_id.isascii()
        and scope.stage_run_id.isdecimal()
        and not scope.stage_run_id.startswith("0")
        and 1 <= len(scope.stage_run_id) <= 19
        and _hex(scope.stage_head_sha, 40)
        and all(
            _hex(value, 64)
            for value in (
                scope.approval_sha256,
                scope.host_pin_sha256,
                scope.marker_pin_sha256,
                scope.recipient_sha256,
                scope.binding_identity_sha256 if resolved else scope.binding_sha256,
                scope.resolution_policy_sha256 if resolved else scope.upstream_ip_sha256,
            )
        )
        and type(scope.max_bytes) is int
        and 0 < scope.max_bytes <= _MAX_RESUME_BYTES
    )


def _approval_valid(scope, approval, now):
    return (
        _scope_valid(scope, now)
        and type(approval) in (ResumeReviewApproval, RegisteredReviewResumeApproval)
        and _valid(approval, now)
        and (
            type(scope) is not ResolvedReviewResumeProviderScope
            or type(approval) is RegisteredReviewResumeApproval
        )
        and approval.stage_run_id == scope.stage_run_id
        and approval.stage_head_sha == scope.stage_head_sha
        and scope.deadline <= approval.expires_at
        and _digest(asdict(approval)) == scope.approval_sha256
    )


def _automatic_approval_valid(scope,approval,now):
    return (_automatic_scope_valid(scope,now) and type(approval) is ActivateVerifiedAutomaticApproval
            and _valid(approval,now) and approval.stage_run_id==scope.stage_run_id
            and approval.stage_head_sha==scope.stage_head_sha and scope.deadline<=approval.expires_at
            and _digest(asdict(approval))==scope.approval_sha256)


def _meter_valid(scope, observation, now):
    return _scope_valid(scope,now) and _meter_fields_valid(scope,observation,now)


def _automatic_meter_valid(scope,observation,now):
    return (_automatic_scope_valid(scope,now) and _meter_fields_valid(scope,observation,now)
        and _automatic_transfer_eligible(scope,now,meter_used=observation.used_bytes))


def _meter_fields_valid(scope,observation,now):
    return (
        type(observation) is ProjectTransferObservation
        and (observation.org_id, observation.project_id) == (scope.org_id, scope.project_id)
        and observation.period_start == datetime(2026, 12, 1, tzinfo=UTC)
        and observation.period_end == _PILOT_END
        and _utc(observation.metadata_updated_at)
        and _utc(observation.captured_at)
        and observation.period_start
        <= observation.metadata_updated_at
        <= observation.captured_at
        <= now
        and timedelta(0) <= now - observation.captured_at <= timedelta(minutes=1)
        and type(observation.provider_cap_bytes) is int
        and observation.provider_cap_bytes == _PROVIDER_CAP
        and type(observation.used_bytes) is int
        and observation.used_bytes >= 0
        and observation.used_bytes + scope.max_bytes + PILOT_MARGIN_BYTES <= _PROVIDER_CAP
    )


def verify_resume_owner_run(client, env, *, scope, approval, host, clock):
    try:
        if not _approval_valid(scope, approval, clock()):
            _hold()
        latest, witness_expires = _verify_same_environment_run(
            client,
            env,
            scope=scope,
            host=host,
            clock=clock,
            workflow=WORKFLOW,
            prefix=PREFIX,
            scope_valid=_scope_valid,
            witness_window=_review_window(scope),
        )

        def authorize(actual, actual_approval):
            try:
                now = clock()
                return (
                    actual == scope
                    and type(actual) is type(scope)
                    and actual_approval == approval
                    and type(actual_approval) is type(approval)
                    and latest <= now < witness_expires
                    and _approval_valid(actual, actual_approval, now)
                )
            except Exception:  # noqa: BLE001
                return False

        return authorize
    except Exception:  # noqa: BLE001
        _hold()


def verify_automatic_owner_run(client,env,*,scope,approval,host,clock):
    try:
        if not _automatic_approval_valid(scope,approval,clock()):
            _hold()
        # An automatic-enabled dispatch cannot be interpreted as a Review run.
        if env.get(AUTOMATIC_PREFIX+"_ENABLED")!="true" or env.get(PREFIX+"_ENABLED")=="true":
            _hold()
        latest,expires=_verify_same_environment_run(client,env,scope=scope,host=host,clock=clock,
            workflow=WORKFLOW,prefix=AUTOMATIC_PREFIX,scope_valid=_automatic_scope_valid,
            witness_window=_automatic_window(scope))
        def authorize(actual,actual_approval):
            try:
                now=clock()
                return (type(actual) is AutomaticActivationProviderScope and actual==scope
                    and type(actual_approval) is ActivateVerifiedAutomaticApproval and actual_approval==approval
                    and latest<=now<expires and _automatic_approval_valid(actual,actual_approval,now))
            except Exception:  # noqa: BLE001 -- unknown scope cannot activate.
                return False
        return authorize
    except Exception:  # noqa: BLE001 -- exact protected owner or hold.
        _hold()


class OneUseResumeTagClaim:
    def __init__(self, *, client, env, pin, approval, authorize, clock):
        self.client = client
        self.transport = client._transport
        self.env = env
        self.pin = pin
        self.approval = approval
        self.authorize = authorize
        self.clock = clock
        self.lock = threading.Lock()
        self.attempted = False

    def __call__(self, scope, observation, free_plan, observed):
        if type(self) is OneUseAutomaticActivationTagClaim:
            return self._claim(scope,observation,free_plan,observed,automatic=True)
        if type(self) is not OneUseResumeTagClaim:
            _hold()
        return self._claim(scope,observation,free_plan,observed,automatic=False)

    def _claim(self,scope,observation,free_plan,observed,*,automatic):
        approval_valid=_automatic_approval_valid if automatic else _approval_valid
        meter_valid=_automatic_meter_valid if automatic else _meter_valid
        window=_automatic_window if automatic else _review_window
        prefix=AUTOMATIC_PREFIX if automatic else PREFIX
        tag=AUTOMATIC_ACTIVATION_TAG if automatic else RESUME_TAG
        receipt_type=ConsumedAutomaticActivation if automatic else ConsumedResume
        with self.lock:
            if self.attempted:
                _hold()
            self.attempted = True
        try:
            p = self.pin
            if (
                type(p) is not ResumeMarkerPin
                or not approval_valid(scope, self.approval, observed)
                or _digest(asdict(p)) != scope.marker_pin_sha256
                or self.env.get(prefix + "_MARKER_PIN_SHA256") != scope.marker_pin_sha256
                or p.owner_verified_exact_bypass is not True
                or type(p.creation_rule_id) is not int
                or type(p.immutable_rule_id) is not int
                or min(p.creation_rule_id, p.immutable_rule_id) <= 0
                or p.creation_rule_id == p.immutable_rule_id
                or p.creation_review_sha256
                != _reviewed_rule(p.creation_rule_id, p.creation_updated_at, True, tag=tag)
                or p.immutable_review_sha256
                != _reviewed_rule(
                    p.immutable_rule_id, p.immutable_updated_at, False, tag=tag
                )
                or not _time(p.creation_updated_at) <= _time(p.captured_at) <= scope.approved_at
                or not _time(p.immutable_updated_at) <= _time(p.captured_at) <= scope.approved_at
                or scope.deadline > _time(p.captured_at) + window(scope)
                or not free_plan.captured_at <= observation.captured_at <= observed
            ):
                _hold()
            latest = observed

            def current():
                nonlocal latest
                now = self.clock()
                if (
                    not latest <= now < _time(p.captured_at) + window(scope)
                    or not meter_valid(scope, observation, now)
                    or not _free_plan_valid(scope, free_plan, now)
                    or self.authorize(scope, self.approval) is not True
                    or not _direct_client(self.client, self.transport)
                ):
                    _hold()
                latest = now
                return now

            at = _consume_fixed_marker(
                client=self.client, env=self.env, pin=p, current=current, tag=tag
            )
            return receipt_type(
                scope, _observation_digest(observation, free_plan), at, self.approval.reservation_id
            )
        except Exception:  # noqa: BLE001
            _hold()


class OneUseAutomaticActivationTagClaim(OneUseResumeTagClaim):
    """Distinct one-use marker; old Review/Pilot/stage markers are never accepted."""


def _receipt_context(scope, approval, recipient):
    if (
        type(scope) not in (ReviewResumeProviderScope, ResolvedReviewResumeProviderScope)
        or (type(approval), approval.action)
        not in (
            (ResumeReviewApproval, "resume_review_one"),
            (RegisteredReviewResumeApproval, "resume_registered_review_one"),
        )
        or _digest(asdict(approval)) != scope.approval_sha256
        or hashlib.sha256(recipient.encode()).hexdigest() != scope.recipient_sha256
    ):
        _hold()
    validate_private_report_recipient(recipient, run_id=int(scope.stage_run_id), attempt=1)
    return {
        "version": (
            "review-registered-resume-receipt-v2"
            if type(approval) is RegisteredReviewResumeApproval
            else "review-resume-receipt-v1"
        ),
        "purpose": "active-control-digest-not-admission",
        "run_id": scope.stage_run_id,
        "head_sha": scope.stage_head_sha,
        "scope_sha256": _digest(asdict(scope)),
        "approval_sha256": scope.approval_sha256,
        "recipient": recipient,
    }


def _receipt_payload(scope, approval, receipt, seal_time):
    if (
        not _approval_valid(scope, approval, seal_time)
        or type(receipt) is not ResumeReviewReceipt
        or receipt.approval_sha256 != scope.approval_sha256
        or receipt.grant_id != approval.grant_id
        or not _hex(receipt.prior_control_sha256, 64)
        or (
            type(approval) is ResumeReviewApproval
            and receipt.prior_control_sha256 != approval.paused_control_sha256
        )
        or not _hex(receipt.active_control_sha256, 64)
        or receipt.active_control_sha256 == receipt.prior_control_sha256
        or not _utc(receipt.committed_at)
        or not scope.approved_at <= receipt.committed_at <= seal_time
    ):
        _hold()
    data = asdict(receipt)
    data["committed_at"] = receipt.committed_at.isoformat()
    return _json({"sealed_at": seal_time.isoformat(), "receipt": data})


def _automatic_receipt_context(scope,approval,recipient):
    if (type(scope) is not AutomaticActivationProviderScope
            or type(approval) is not ActivateVerifiedAutomaticApproval
            or approval.action!="activate_verified_automatic_one"
            or _digest(asdict(approval))!=scope.approval_sha256
            or hashlib.sha256(recipient.encode()).hexdigest()!=scope.recipient_sha256):
        _hold()
    validate_private_report_recipient(recipient,run_id=int(scope.stage_run_id),attempt=1)
    return {"version":"automatic-verified-activation-receipt-v1",
        "purpose":"active-automatic-control-digest-not-admission","run_id":scope.stage_run_id,
        "head_sha":scope.stage_head_sha,"scope_sha256":_digest(asdict(scope)),
        "approval_sha256":scope.approval_sha256,"recipient":recipient}


def _automatic_receipt_payload(scope,approval,receipt,seal_time):
    if (not _automatic_approval_valid(scope,approval,seal_time) or type(receipt) is not ResumeReviewReceipt
            or receipt.approval_sha256!=scope.approval_sha256 or receipt.grant_id!=approval.grant_id
            or not _hex(receipt.prior_control_sha256,64)
            or receipt.prior_control_sha256!=approval.paused_control_sha256
            or not _hex(receipt.active_control_sha256,64) or receipt.prior_control_sha256==receipt.active_control_sha256
            or not _utc(receipt.committed_at) or not scope.approved_at<=receipt.committed_at<=seal_time):
        _hold()
    data=asdict(receipt)
    data["committed_at"]=receipt.committed_at.isoformat()
    return _json({"sealed_at":seal_time.isoformat(),"receipt":data})


def seal_resume_receipt(scope, approval, receipt, recipient, seal_time):
    return _seal_activation_receipt(_receipt_context(scope,approval,recipient),
        _receipt_payload(scope,approval,receipt,seal_time),recipient)


def seal_automatic_activation_receipt(scope,approval,receipt,recipient,seal_time):
    return _seal_activation_receipt(_automatic_receipt_context(scope,approval,recipient),
        _automatic_receipt_payload(scope,approval,receipt,seal_time),recipient)


def _seal_activation_receipt(header,raw,recipient):
    ephemeral = X25519PrivateKey.generate()
    nonce = os.urandom(12)
    public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
    header.update(ephemeral=recipient_public_key(ephemeral), nonce=_b64(nonce))
    aad = _json(header)
    return _json(
        {
            **header,
            "ciphertext": _b64(AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)),
        }
    )


def open_resume_receipt(scope,approval,recipient_key,envelope,now):
    return _open_activation_receipt(scope,approval,recipient_key,envelope,now,automatic=False)


def open_automatic_activation_receipt(scope,approval,recipient_key,envelope,now):
    return _open_activation_receipt(scope,approval,recipient_key,envelope,now,automatic=True)


def _open_activation_receipt(scope,approval,recipient_key,envelope,now,*,automatic):
    context=_automatic_receipt_context if automatic else _receipt_context
    payload=_automatic_receipt_payload if automatic else _receipt_payload
    try:
        recipient = recipient_public_key(recipient_key)
        expected = context(scope, approval, recipient)
        body = _parse(envelope, 8192)
        if set(body) != set(expected) | {"ephemeral", "nonce", "ciphertext"} or any(
            type(body[k]) is not type(v) or body[k] != v for k, v in expected.items()
        ):
            _hold()
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=4096)
        aad = _json({k: v for k, v in body.items() if k != "ciphertext"})
        raw = AESGCM(_derive(recipient_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        data = _parse(raw, 4096)
        if set(data) != {"sealed_at", "receipt"}:
            _hold()
        sealed_at = datetime.fromisoformat(data["sealed_at"])
        fields = data["receipt"]
        fields["committed_at"] = datetime.fromisoformat(fields["committed_at"])
        receipt = ResumeReviewReceipt(**fields)
        if (
            payload(scope, approval, receipt, sealed_at) != raw
            or not _utc(now)
            or not sealed_at <= now < receipt.committed_at + timedelta(hours=1)
        ):
            _hold()
        return receipt
    except Exception:  # noqa: BLE001
        _hold()


class _ResumeTransport(_CountedNativeTransport):
    def __init__(self, *, binding, scope, receipt, deadline, dial, driver, clock):
        receipt_type=ConsumedAutomaticActivation if type(scope) is AutomaticActivationProviderScope else ConsumedResume
        if type(receipt) is not receipt_type or type(receipt.scope) is not type(scope) or receipt.scope != scope:
            _hold()
        super().__init__(
            binding=binding,
            ceiling=scope.max_bytes,
            deadline=deadline,
            dial=dial,
            driver=driver,
            clock=clock,
        )
        self._bound = True
        self._opened = False
        self._one_open = threading.Lock()

    def __call__(self, *, site, database_url, **kwargs):
        with self._one_open:
            if self._opened:
                _hold()
            self._opened = True
        return super().__call__(site=site, database_url=database_url, **kwargs)


def resume_provider_backed_review(
    *,
    scope,
    approval,
    recipient,
    authorize,
    consume_once,
    meter_client,
    meter_api_key,
    load_binding,
    dial,
    driver,
    clock,
    monotonic=time.monotonic,
    prepare_resolved_dial=None,
):
    return _provider_backed_activation(scope=scope,approval=approval,recipient=recipient,authorize=authorize,
        consume_once=consume_once,meter_client=meter_client,meter_api_key=meter_api_key,load_binding=load_binding,
        dial=dial,driver=driver,clock=clock,monotonic=monotonic,prepare_resolved_dial=prepare_resolved_dial,automatic=False)


def activate_provider_backed_automatic(
    *,
    scope,
    approval,
    recipient,
    authorize,
    consume_once,
    meter_client,
    meter_api_key,
    load_binding,
    dial,
    driver,
    clock,
    monotonic=time.monotonic,
    prepare_resolved_dial=None,
):
    return _provider_backed_activation(scope=scope,approval=approval,recipient=recipient,authorize=authorize,
        consume_once=consume_once,meter_client=meter_client,meter_api_key=meter_api_key,load_binding=load_binding,
        dial=dial,driver=driver,clock=clock,monotonic=monotonic,prepare_resolved_dial=prepare_resolved_dial,automatic=True)


def _provider_backed_activation(
    *,
    scope,
    approval,
    recipient,
    authorize,
    consume_once,
    meter_client,
    meter_api_key,
    load_binding,
    dial,
    driver,
    clock,
    monotonic=time.monotonic,
    prepare_resolved_dial=None,
    automatic=False,
):
    approval_valid=_automatic_approval_valid if automatic else _approval_valid
    meter_valid=_automatic_meter_valid if automatic else _meter_valid
    receipt_context=_automatic_receipt_context if automatic else _receipt_context
    seal_receipt=seal_automatic_activation_receipt if automatic else seal_resume_receipt
    receipt_type=ConsumedAutomaticActivation if automatic else ConsumedResume
    try:
        from psycopg.rows import dict_row

        from job_scout.storage.postgres import PostgresRepository

        before = clock()
        if (
            not approval_valid(scope, approval, before)
            or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"
            or authorize(scope, approval) is not True
        ):
            _hold()
        receipt_context(scope, approval, recipient)
        if any(name.startswith("PG") for name in os.environ):
            _hold()
        # Parse and authenticate the stable exact connection binding without
        # issuing a DB connection. A wrong DSN cannot consume the marker.
        binding = load_binding()
        resolved = automatic or type(scope) is ResolvedReviewResumeProviderScope
        if resolved:
            if _binding_identity_digest(binding) != scope.binding_identity_sha256:
                _hold()
            runtime_binding_sha = _trusted_system_ca_digest(binding)
        else:
            if _binding_digest(binding) != scope.binding_sha256:
                _hold()
            runtime_binding_sha = scope.binding_sha256
        if resolved != callable(prepare_resolved_dial):
            _hold()
        if resolved and dial is not None or not resolved and not callable(dial):
            _hold()
        free_plan = read_free_plan_observation(
            meter_client, api_key=meter_api_key, expected_org_id=scope.org_id, clock=clock
        )
        if not _free_plan_valid(scope, free_plan, clock()):
            _hold()
        observation = read_project_transfer_observation(
            meter_client,
            api_key=meter_api_key,
            expected_org_id=scope.org_id,
            expected_project_id=scope.project_id,
            expected_provider_cap_bytes=_PROVIDER_CAP,
            clock=clock,
        )
        observed = clock()
        if (
            not meter_valid(scope, observation, observed)
            or not _free_plan_valid(scope, free_plan, observed)
            or not before <= free_plan.captured_at <= observation.captured_at <= observed
            or authorize(scope, approval) is not True
        ):
            _hold()
        if resolved:
            prior_observed = observed
            dial = prepare_resolved_dial(binding)
            observed = clock()
            if (
                observed < prior_observed
                or not callable(dial)
                or not meter_valid(scope, observation, observed)
                or not _free_plan_valid(scope, free_plan, observed)
                or authorize(scope, approval) is not True
            ):
                _hold()
        receipt = consume_once(scope, observation, free_plan, observed)
        at = clock()
        if (
            type(receipt) is not receipt_type
            or type(receipt.scope) is not type(scope)
            or receipt.scope != scope
            or receipt.reservation_id != approval.reservation_id
            or receipt.observation_sha256 != _observation_digest(observation, free_plan)
            or not _utc(receipt.consumed_at)
            or not observed <= receipt.consumed_at <= at
            or not meter_valid(scope, observation, at)
            or not _free_plan_valid(scope, free_plan, at)
            or authorize(scope, approval) is not True
        ):
            _hold()
        if (
            _trusted_system_ca_digest(binding) if resolved else _binding_digest(binding)
        ) != runtime_binding_sha:
            _hold()
        latest = at
        clock_lock = threading.Lock()

        def checked_clock():
            nonlocal latest
            with clock_lock:
                now = clock()
                if (
                    not approval_valid(scope, approval, now)
                    or now < latest
                    or authorize(scope, approval) is not True
                ):
                    _hold()
                latest = now
                return now

        start = checked_clock()
        if not meter_valid(scope, observation, start) or not _free_plan_valid(
            scope, free_plan, start
        ):
            _hold()

        def checked_dial(target, timeout):
            now = checked_clock()
            if resolved and _trusted_system_ca_digest(binding) != runtime_binding_sha:
                _hold()
            if (
                target != binding.target
                or not meter_valid(scope, observation, now)
                or not _free_plan_valid(scope, free_plan, now)
            ):
                _hold()
            bound = min(
                timeout,
                (scope.deadline - now).total_seconds(),
                (observation.captured_at + timedelta(minutes=1) - now).total_seconds(),
                (free_plan.captured_at + timedelta(minutes=1) - now).total_seconds(),
            )
            if not math.isfinite(bound) or bound <= 0:
                _hold()
            return dial(target, bound)

        deadline = monotonic() + (scope.deadline - start).total_seconds()
        if not math.isfinite(deadline):
            _hold()
        transport = _ResumeTransport(
            binding=binding,
            scope=scope,
            receipt=receipt,
            deadline=deadline,
            dial=checked_dial,
            driver=driver,
            clock=monotonic,
        )
        with (
            transport,
            SequentialCountedRepositorySession(
                controlled_connector=transport,
                database_url=binding.database_url,
                row_factory=dict_row,
                clock=checked_clock,
                deadline=scope.deadline,
                max_leases=2,
            ) as session,
        ):
            repository = PostgresRepository(binding.database_url, initialized_only=True)
            activate = (
                activate_verified_automatic_one if automatic else resume_registered_review_one
                if type(approval) is RegisteredReviewResumeApproval
                else resume_review_one
            )
            result = activate(
                repository=repository,
                approval=approval,
                authorize=lambda actual, actual_session: (
                    actual == approval
                    and actual_session is session
                    and authorize(scope, actual) is True
                ),
            )
        if transport.counters[0] != 1 or sum(transport.counters[1:]) > scope.max_bytes:
            _hold()
        return seal_receipt(scope, approval, result, recipient, checked_clock()), sum(
            transport.counters[1:]
        )
    except Exception:  # noqa: BLE001
        _hold()
