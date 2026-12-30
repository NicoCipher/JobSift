"""Resume launcher reuses stable dedicated DB credentials, never source/Sheets."""

import json
from dataclasses import asdict
from datetime import datetime

import httpx
import pytest
from test_neon_review_resume_runtime import NOW, fixture

from job_scout import neon_review_resume_launcher as launcher
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld


def _record(value):
    return json.dumps(
        asdict(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=lambda item: item.isoformat() if type(item) is datetime else None,
    )


@pytest.mark.parametrize("case", ["valid", "disabled", "owner_held"])
def test_resume_stable_credential_scope(monkeypatch, case):
    scope, approval, host, pin, _, recipient = fixture()
    reads = []

    class Env(dict):
        def get(self, name, *args):
            reads.append(name)
            return super().get(name, *args)

    env = Env(
        {
            "JOBSIFT_NEON_RESUME_ENABLED": "false" if case == "disabled" else "true",
            "JOBSIFT_NEON_TRANSFER_GUARD": "true",
            "JOBSIFT_NEON_RESUME_SCOPE": _record(scope),
            "JOBSIFT_NEON_RESUME_APPROVAL": _record(approval),
            "JOBSIFT_NEON_RESUME_HOST_PIN": _record(host),
            "JOBSIFT_NEON_RESUME_MARKER_PIN": _record(pin),
            "JOBSIFT_NEON_RESUME_RECEIPT_RECIPIENT": recipient,
            "JOBSIFT_NEON_PREP_DB_HOST": "fictional.invalid",
            "JOBSIFT_NEON_PREP_UPSTREAM_IP": "fixture",
            "JOBSIFT_NEON_PREP_METER_KEY": "fixture",
        }
    )
    calls = []

    def owner(client, actual, **kwargs):
        calls.append("owner")
        if case == "owner_held":
            raise ProviderPilotHeld("held")
        assert (
            kwargs["scope"] == scope and kwargs["approval"] == approval and kwargs["host"] == host
        )
        return lambda a, b: a == scope and b == approval

    def dial(*args):
        calls.append("literal-dial")
        return object()

    def run(**kwargs):
        calls.append("resume")
        assert (
            kwargs["scope"] == scope
            and kwargs["approval"] == approval
            and kwargs["recipient"] == recipient
        )
        assert kwargs["authorize"](scope, approval)
        assert "JOBSIFT_NEON_PREP_DATABASE_DSN" not in reads
        return b"fictional encrypted receipt", 12

    monkeypatch.setattr(launcher, "verify_resume_owner_run", owner)
    monkeypatch.setattr(launcher, "_literal_dial", dial)
    monkeypatch.setattr(launcher, "resume_provider_backed_review", run)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    if case == "valid":
        assert launcher.run_protected_resume(env, clock=lambda: NOW) == (
            b"fictional encrypted receipt",
            12,
        )
        assert calls == ["owner", "literal-dial", "resume"]
    else:
        with pytest.raises(ProviderPilotHeld):
            launcher.run_protected_resume(env, clock=lambda: NOW)
        assert calls == ([] if case == "disabled" else ["owner"])
        assert "JOBSIFT_NEON_PREP_DB_HOST" not in reads
    assert not any("SOURCE_" in name or "GOOGLE" in name or "PILOT_" in name for name in reads)


@pytest.mark.parametrize("case",["valid","disabled","owner_held","both","old_action","wrong_event"])
def test_automatic_launcher_distinct_exact_action(monkeypatch,tmp_path,case):
    from test_neon_review_resume_runtime import activation_fixture

    from job_scout.neon_review_resume_runtime import OneUseAutomaticActivationTagClaim
    scope,approval,host,pin,_,recipient=activation_fixture(True)
    prefix=launcher.AUTOMATIC_PREFIX
    event=tmp_path/"event.json"
    event.write_text(json.dumps({"inputs":{"owner_automatic":"false" if case=="wrong_event" else "true",
        "owner_resume":"false"}}))
    if case=="old_action":
        _,approval,*_=fixture()
    env={prefix+"_ENABLED":"false" if case=="disabled" else "true",
        "JOBSIFT_NEON_RESUME_ENABLED":"true" if case=="both" else "false",
        "JOBSIFT_NEON_TRANSFER_GUARD":"true","GITHUB_EVENT_PATH":str(event),
        prefix+"_SCOPE":_record(scope),prefix+"_APPROVAL":_record(approval),
        prefix+"_HOST_PIN":_record(host),prefix+"_MARKER_PIN":_record(pin),prefix+"_RECEIPT_RECIPIENT":recipient,
        "JOBSIFT_NEON_PREP_DB_HOST":"fixture.neon.tech","JOBSIFT_NEON_PREP_METER_KEY":"fictional"}
    calls=[]
    def owner(_client,_env,**kw):
        calls.append("owner")
        if case=="owner_held":
            raise ProviderPilotHeld("held")
        assert kw["scope"]==scope and kw["approval"]==approval
        return lambda *_:True
    def activate(**kw):
        calls.append("auto")
        assert kw["scope"]==scope and kw["approval"]==approval
        assert type(kw["consume_once"]) is OneUseAutomaticActivationTagClaim
        assert kw["dial"] is None and callable(kw["prepare_resolved_dial"])
        return b"fictional ciphertext",12
    monkeypatch.setattr(launcher,"verify_automatic_owner_run",owner)
    monkeypatch.setattr(launcher,"activate_provider_backed_automatic",activate)
    monkeypatch.setattr(launcher,"resume_provider_backed_review",lambda **_:pytest.fail("Review reused"))
    monkeypatch.setattr(httpx.HTTPTransport,"handle_request",lambda *_:pytest.fail("network forbidden"))
    # Exact record parsing accepts the dataclass field set, so wrong action is
    # rejected by the real owner boundary before any counted operations.
    if case=="old_action":
        from job_scout.neon_review_resume_runtime import verify_automatic_owner_run
        monkeypatch.setattr(launcher,"verify_automatic_owner_run",verify_automatic_owner_run)
    if case=="valid":
        assert launcher.run_protected_automatic_activation(env,clock=lambda:NOW)==(b"fictional ciphertext",12)
        assert calls==["owner","auto"]
    else:
        with pytest.raises(ProviderPilotHeld):
            launcher.run_protected_automatic_activation(env,clock=lambda:NOW)
        assert "auto" not in calls
