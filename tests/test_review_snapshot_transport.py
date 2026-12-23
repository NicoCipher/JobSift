import base64
import json

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout import review_snapshot

KEY = b"r" * 32
REQUEST = "01234567-89ab-4cde-8fab-0123456789ab"
PAYLOAD = {"schema_version": "operator-review-v1", "items": [{
    "application_link": "https://jobs.example.net/private-shortlist",
    "company": "Company not for logs",
    "title": "Private title",
    "notes": "x" * 20_000,
}]}


def _env(monkeypatch):
    monkeypatch.setenv("JOBSIFT_PROFILE_CONTROL_ID", "0" * 16)
    monkeypatch.setenv("JOBSIFT_REVIEW_BATCH_ID", "batch")
    monkeypatch.setenv("JOBSIFT_REVIEW_REQUEST_ID", REQUEST)


def test_review_workflow_output_is_ciphertext_and_authoritative_payload_round_trips(monkeypatch, capsys):
    _env(monkeypatch)
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(KEY).decode().rstrip("="))
    monkeypatch.setattr(review_snapshot, "create_repository", lambda _: object())
    monkeypatch.setattr(review_snapshot, "review_snapshot", lambda *_a, **_k: PAYLOAD)
    review_snapshot.main()

    output = capsys.readouterr().out
    for field in ("Private title", "Company not for logs", "private-shortlist", "JOBSIFT_REVIEW_STATE="):
        assert field not in output
    lines = output.splitlines()
    assert len(lines) > 1
    parts = []
    for index, line in enumerate(lines, start=1):
        prefix = f"JOBSIFT_SEALED_REVIEW={REQUEST}:{index}/{len(lines)}:"
        assert line.startswith(prefix)
        parts.append(line.removeprefix(prefix))
    version, nonce, ciphertext, tag = "".join(parts).split(".")
    assert version == "v1"

    def decode(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    secret = AESGCM(KEY)
    body = decode(ciphertext) + decode(tag)
    associated = ("jobsift-client-review-v1:" + REQUEST).encode()
    assert json.loads(secret.decrypt(decode(nonce), body, associated)) == PAYLOAD
    with pytest.raises(InvalidTag):
        secret.decrypt(decode(nonce), body, associated + b"wrong")


@pytest.mark.parametrize("key", ["", "not-the-review-key"])
def test_review_workflow_without_config_never_connects_or_prints(monkeypatch, capsys, key):
    _env(monkeypatch)
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", key)
    monkeypatch.setattr(review_snapshot, "create_repository", lambda _: pytest.fail("opened database"))
    with pytest.raises(SystemExit, match="Secure review transport is not configured"):
        review_snapshot.main()
    assert not capsys.readouterr().out


def test_review_workflow_error_never_prints_sensitive_exception(monkeypatch, capsys):
    _env(monkeypatch)
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(KEY).decode().rstrip("="))

    def fail(_):
        raise RuntimeError("sensitive client data from the repository")

    monkeypatch.setattr(review_snapshot, "create_repository", fail)
    with pytest.raises(SystemExit, match="could not read and protect review evidence") as caught:
        review_snapshot.main()
    assert caught.value.__suppress_context__
    assert not capsys.readouterr().out
