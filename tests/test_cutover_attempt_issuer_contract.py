from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from job_scout.delivery_profiles import delivery_profile_control_id
from validation.cutover_attempt_issuer_v1.contract import (
    OIDC_ISSUER,
    ExpectedWorkload,
    FixtureClaims,
    HumanEndorsement,
    IndependentPins,
    LockedCheckpoint,
    NativeEnvelope,
    ProfileCheckpoint,
    certified_sha,
    signing_bytes,
)
from validation.post_cutover_inventory_v1.proof import ApprovedReference, CutoverRequest

AT = datetime(2026, 1, 1, 12, tzinfo=UTC)


def _at(seconds):
    return AT + timedelta(seconds=seconds)


@pytest.fixture
def signed_inputs():
    # Ephemeral synthetic keys only. No token acquisition, JWT use, key files,
    # providers, production credentials, database calls, or workflow requests.
    workload_key = Ed25519PrivateKey.generate()
    owner_key = Ed25519PrivateKey.generate()
    native_proof = "c" * 64
    request = CutoverRequest(
        "fixture-request", "fixture-client", "fixture-jobs", "fixture-cutover",
        7, AT, _at(300), "a" * 64, "b" * 64, ("greenhouse:fixture",),
    )
    checkpoint = ProfileCheckpoint(
        client_id=request.client_id, destination_id=request.destination_id,
        control_id=delivery_profile_control_id(request.client_id, request.destination_id),
        epoch="d" * 64, registration_sha256="e" * 64, briefing_sha256="f" * 64,
        cutover_id=request.cutover_id, cutoff=AT, request_sha256=request.digest(),
    )
    gh = ExpectedWorkload(
        repository="synthetic/fixture", repository_id="800001", repository_owner_id="800002",
        audience="urn:fixture:cutover-review", subject="repo:synthetic/fixture:ref:refs/heads/main",
        ref="refs/heads/main", workflow_ref="synthetic/fixture/.github/workflows/fixture.yml@refs/heads/main",
        workflow_sha="a" * 40, event_name="workflow_dispatch", run_id="800003", run_attempt="1",
    )
    pins = IndependentPins(
        checkpoint, gh, native_proof, "urn:fixture:independent-owner-issuer", "fixture-human-account",
        "fixture-owner-key", owner_key.public_key(), "fixture-provenance-key", workload_key.public_key(),
    )
    reference = ApprovedReference("fixture-reference", request.digest(), "1" * 64)
    envelope = NativeEnvelope(
        job_issuer=OIDC_ISSUER, workload=gh, jti="fixture-safe-jti",
        oidc_issued_at=_at(15), oidc_not_before=_at(15), oidc_expires_at=_at(90),
        validator_key_id=pins.workload_key_id, certified_at=_at(35), expires_at=_at(200),
        checkpoint=checkpoint, reference_sha256=reference.digest(), report_sha256=reference.report_sha256,
        artifact_set_sha256="2" * 64, native_run_id="fixture-native-fan-in", native_proof_sha256=native_proof,
        native_status="complete", started_at=_at(10), finished_at=_at(20), persisted_at=_at(30),
    )
    workload_sig = workload_key.sign(signing_bytes("native", envelope))
    approval = HumanEndorsement(
        approval_key_id=pins.approver_key_id, owner_issuer=pins.owner_issuer, owner_subject=pins.owner_subject,
        approval_id="fixture-explicit-review-approval", auth_event_sha256="3" * 64,
        authentication="independent_owner_step_up", authenticated_at=_at(40),
        signed_at=_at(45), expires_at=_at(250), decision="prepare_first_review_only",
        certified_envelope_sha256=certified_sha(envelope, workload_sig), checkpoint=checkpoint,
    )
    signed = {
        "pins": pins, "request": request, "reference": reference, "envelope": envelope,
        "envelope_signature": workload_sig, "approval": approval,
        "approval_signature": owner_key.sign(signing_bytes("human", approval)),
        "clock": lambda: _at(50), "read_locked": lambda: LockedCheckpoint(checkpoint, True, False),
    }
    return signed, workload_key, owner_key


def _resign(signed, workflow_key, owner_key, *, envelope=None, human=None):
    envelope = envelope or signed["envelope"]
    workload_sig = workflow_key.sign(signing_bytes("native", envelope))
    approval = signed["approval"].model_copy(update={
        "certified_envelope_sha256": certified_sha(envelope, workload_sig),
    } | (human or {}))
    return signed | {
        "envelope": envelope, "envelope_signature": workload_sig, "approval": approval,
        "approval_signature": owner_key.sign(signing_bytes("human", approval)),
    }


def test_only_one_exact_review_authorization_survives_two_callers(signed_inputs):
    signed, _, _ = signed_inputs
    ledger = FixtureClaims()

    def call():
        try:
            return ledger.take(**signed)
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: call(), range(2)))
    assert result.count("attempt, approval, artifact, or checkpoint already consumed") == 1
    receipt = next(x for x in result if not isinstance(x, str))
    assert receipt.intent == "prepare_first_review_only"
    assert receipt.approved_ref_sha256 == signed["reference"].digest()
    assert receipt.attempt == ("800001", "800003", "1")


@pytest.mark.parametrize(("field", "value"), [
    ("repository", "lookalike/fixture"), ("repository_id", "800010"),
    ("repository_owner_id", "800011"), ("audience", "urn:fixture:unrelated"),
    ("subject", "repo:synthetic/fixture:pull_request"), ("ref", "refs/heads/other"),
    ("workflow_ref", "synthetic/fixture/.github/workflows/other.yml@refs/heads/main"),
    ("workflow_sha", "b" * 40), ("run_id", "800099"), ("run_attempt", "2"),
])
def test_authentic_but_wrong_workload_is_not_authorized(signed_inputs, field, value):
    signed, workflow_key, owner_key = signed_inputs
    workload = signed["envelope"].workload.model_copy(update={field: value})
    changed = signed["envelope"].model_copy(update={"workload": workload})
    with pytest.raises(ValueError, match="identity"):
        FixtureClaims().take(**_resign(signed, workflow_key, owner_key, envelope=changed))


def test_no_shared_identity_and_no_artifact_substitution(signed_inputs):
    signed, workflow_key, owner_key = signed_inputs
    with pytest.raises(ValueError, match="independent approval"):
        FixtureClaims().take(**(signed | {"pins": None}))
    with pytest.raises(ValueError, match="independent signing"):
        FixtureClaims().take(**(signed | {
            "pins": replace(signed["pins"], approver_public=workflow_key.public_key()),
        }))
    with pytest.raises(ValueError, match="unverified independent"):
        FixtureClaims().take(**(signed | {
            "approval_signature": workflow_key.sign(signing_bytes("human", signed["approval"])),
        }))
    altered = signed["envelope"].model_copy(update={"artifact_set_sha256": "4" * 64})
    with pytest.raises(ValueError, match="exact certified envelope"):
        FixtureClaims().take(**(signed | {
            "envelope": altered, "envelope_signature": workflow_key.sign(signing_bytes("native", altered)),
        }))
    with pytest.raises(ValueError, match="authenticated owner"):
        FixtureClaims().take(**_resign(
            signed, workflow_key, owner_key, human={"owner_subject": "fixture-other-account"},
        ))


@pytest.mark.parametrize("state", ["epoch", "marker", "pending", "expired_after_validation"])
def test_locked_checkpoint_drift_never_consumes_the_approval(signed_inputs, state):
    signed, _, _ = signed_inputs
    checkpoint = signed["pins"].checkpoint
    ledger = FixtureClaims()
    changes = {}
    if state == "epoch":
        changes["read_locked"] = lambda: LockedCheckpoint(
            checkpoint.model_copy(update={"epoch": "5" * 64}), True, False,
        )
    elif state == "marker":
        changes["read_locked"] = lambda: LockedCheckpoint(checkpoint, False, False)
    elif state == "pending":
        changes["read_locked"] = lambda: LockedCheckpoint(checkpoint, True, True)
    else:
        clock = iter([_at(50), _at(200)])
        changes["clock"] = lambda: next(clock)
    with pytest.raises(ValueError, match="checkpoint, quarantine, pending state, or time changed"):
        ledger.take(**(signed | changes))
    assert ledger.take(**signed).intent == "prepare_first_review_only"


def test_native_failures_expired_and_same_approval_repacked_hold(signed_inputs):
    signed, workflow_key, owner_key = signed_inputs
    ledger = FixtureClaims()
    with pytest.raises(ValueError, match="expired"):
        ledger.take(**(signed | {"clock": lambda: _at(250)}))
    with pytest.raises(ValueError, match="pre-cutover"):
        ledger.take(**_resign(signed, workflow_key, owner_key, envelope=signed["envelope"].model_copy(
            update={"started_at": AT},
        )))
    with pytest.raises(ValueError, match="exact cutover"):
        ledger.take(**_resign(signed, workflow_key, owner_key, envelope=signed["envelope"].model_copy(
            update={"native_proof_sha256": "7" * 64},
        )))
    assert ledger.take(**signed).intent == "prepare_first_review_only"
    with pytest.raises(ValueError, match="already consumed"):
        ledger.take(**_resign(signed, workflow_key, owner_key, human={"approval_id": "fresh-label-same-run"}))


def test_artifact_cannot_be_rekeyed_into_a_different_approved_epoch(signed_inputs):
    signed, workflow_key, owner_key = signed_inputs
    ledger = FixtureClaims()
    ledger.take(**signed)
    request = replace(signed["request"], request_id="fixture-second-request", cutover_id="fixture-second-cutover")
    previous = signed["pins"].checkpoint
    checkpoint = previous.model_copy(update={
        "epoch": "4" * 64, "cutover_id": request.cutover_id, "request_sha256": request.digest(),
    })
    reference = ApprovedReference("fixture-second-reference", request.digest(), "5" * 64)
    workflow = signed["envelope"].workload.model_copy(update={"run_id": "800101"})
    envelope = signed["envelope"].model_copy(update={
        "checkpoint": checkpoint, "workload": workflow, "jti": "fixture-second-jti",
        "native_run_id": "fixture-second-native-id", "reference_sha256": reference.digest(),
        "report_sha256": reference.report_sha256,
    })
    rebound = _resign(
        signed | {
            "pins": replace(signed["pins"], checkpoint=checkpoint, workload=workflow),
            "request": request, "reference": reference,
            "read_locked": lambda: LockedCheckpoint(checkpoint, True, False),
        },
        workflow_key, owner_key, envelope=envelope,
        human={"approval_id": "fixture-second-approval", "auth_event_sha256": "6" * 64, "checkpoint": checkpoint},
    )
    assert FixtureClaims().take(**rebound).intent == "prepare_first_review_only"
    with pytest.raises(ValueError, match="already consumed"):
        ledger.take(**rebound)


def test_both_authorities_must_have_been_valid_at_certification(signed_inputs):
    signed, workflow_key, owner_key = signed_inputs
    with pytest.raises(ValueError, match="expired"):
        FixtureClaims().take(**_resign(
            signed, workflow_key, owner_key, human={"authenticated_at": _at(34)},
        ))
    expired_job = signed["envelope"].model_copy(update={"oidc_expires_at": _at(35)})
    with pytest.raises(ValueError, match="expired"):
        FixtureClaims().take(**_resign(signed, workflow_key, owner_key, envelope=expired_job))
