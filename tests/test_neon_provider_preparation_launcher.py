"""Synthetic protected launcher order; no provider or live DB access."""

import base64
import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from test_neon_provider_backed_preparation_receipt import NOW, fixture

from job_scout import neon_provider_preparation_launcher as launcher
from job_scout.neon_preparation_owner_gate import PreparationHostPin
from job_scout.neon_preparation_source_gate import PreparationSourcePin
from job_scout.neon_preparation_tag_claim import PreparationMarkerPin
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest
from job_scout.private_link_report import _b64, generate_recipient_key


def _record(value):
    return json.dumps(
        asdict(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=lambda item: item.isoformat() if type(item) is datetime else None,
    )


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "disabled",
        "wrong_guard",
        "owner_held",
        "wrong_archive",
        "source_held",
        "missing_key",
    ],
)
def test_stage_launcher_order(monkeypatch, case):
    scope, approval, _, _, recipient = fixture("append_one")
    update = (NOW - timedelta(minutes=3)).isoformat()
    host = PreparationHostPin(123, 456, update, True, True, NOW.isoformat(), "8" * 64)
    pin = PreparationSourcePin(1, 2, 3, "4" * 64)
    marker = PreparationMarkerPin(5, update, 6, update, True, NOW.isoformat(), "a" * 64, "b" * 64)
    scope = replace(
        scope,
        host_pin_sha256=_digest(asdict(host)),
        source_artifact_pin_sha256=_digest(asdict(pin)),
        marker_pin_sha256=_digest(asdict(marker)),
    )
    key = generate_recipient_key()
    raw_key = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    reads = []

    class ProtectedEnv(dict):
        def get(self, name, *args):
            reads.append(name)
            return super().get(name, *args)

    env = ProtectedEnv(
        {
            "JOBSIFT_NEON_PREP_ENABLED": "true" if case != "disabled" else "false",
            "JOBSIFT_NEON_TRANSFER_GUARD": "true" if case != "wrong_guard" else "false",
            "JOBSIFT_NEON_PREP_SCOPE": _record(scope),
            "JOBSIFT_NEON_PREP_APPROVAL": _record(approval),
            "JOBSIFT_NEON_PREP_HOST_PIN": _record(host),
            "JOBSIFT_NEON_PREP_SOURCE_PIN": _record(pin),
            "JOBSIFT_NEON_PREP_MARKER_PIN": _record(marker),
            "GITHUB_TOKEN": "fixture",
            "JOBSIFT_NEON_PREP_SOURCE_ARCHIVE_B64": base64.b64encode(
                b"fictional encrypted zip"
            ).decode()
            if case != "wrong_archive"
            else "invalid!",
            "JOBSIFT_NEON_PREP_SOURCE_PRIVATE_KEY": _b64(raw_key) if case != "missing_key" else "",
            "JOBSIFT_NEON_PREP_RECEIPT_RECIPIENT": recipient,
            "JOBSIFT_NEON_PREP_DB_HOST": "fictional.invalid",
            "JOBSIFT_NEON_PREP_UPSTREAM_IP": "fixture",
            "JOBSIFT_NEON_PREP_METER_KEY": "fixture",
        }
    )
    calls = []

    def owner(client, provided, **kwargs):
        calls.append("owner")
        if case == "owner_held":
            raise ProviderPilotHeld("held")
        assert (
            kwargs["scope"] == scope and kwargs["approval"] == approval and kwargs["host"] == host
        )
        return lambda a, b: a == scope and b == approval

    def source(client, token, **kwargs):
        calls.append("source")
        if case == "source_held":
            raise ProviderPilotHeld("held")
        assert kwargs["pin"] == pin and kwargs["archive"] == b"fictional encrypted zip"
        return b"fictional ciphertext"

    def dial(*args):
        calls.append("dial_setup")
        return object()

    def prepare(**kwargs):
        calls.append("prepare")
        assert kwargs["scope"] == scope and kwargs["approval"] == approval
        assert (
            kwargs["envelope"] == b"fictional ciphertext"
            and kwargs["receipt_recipient"] == recipient
        )
        assert kwargs["authorize"](scope, approval)
        assert "JOBSIFT_NEON_PREP_DATABASE_DSN" not in reads
        return b"fictional result ciphertext", 123

    monkeypatch.setattr(launcher, "verify_preparation_owner_run", owner)
    monkeypatch.setattr(launcher, "authenticate_preparation_source", source)
    monkeypatch.setattr(launcher, "_literal_dial", dial)
    monkeypatch.setattr(launcher, "prepare_provider_backed_candidate", prepare)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    if case == "valid":
        assert launcher.run_protected_preparation(env, clock=lambda: NOW) == (
            b"fictional result ciphertext",
            123,
        )
        assert calls == ["owner", "source", "dial_setup", "prepare"]
    else:
        with pytest.raises(ProviderPilotHeld):
            launcher.run_protected_preparation(env, clock=lambda: NOW)
        expected = {
            "disabled": [],
            "wrong_guard": [],
            "owner_held": ["owner"],
            "wrong_archive": ["owner"],
            "source_held": ["owner", "source"],
            "missing_key": ["owner", "source"],
        }
        assert calls == expected[case]
        assert "JOBSIFT_NEON_PREP_METER_KEY" not in reads
    if case in {"disabled", "wrong_guard", "owner_held", "wrong_archive", "source_held"}:
        assert "JOBSIFT_NEON_PREP_SOURCE_PRIVATE_KEY" not in reads
    assert "JOBSIFT_NEON_PREP_DATABASE_DSN" not in reads
