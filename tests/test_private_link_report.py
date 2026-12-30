"""Only synthetic URLs and keys. No socket or workflow interaction."""
from __future__ import annotations

import base64
import json
import socket
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from job_scout import private_link_report as report

RUN = 123456789
ATTEMPT = 1
UUID = "12345678-1234-4234-8234-123456789abc"
URLS = {
    "greenhouse": "https://job-boards.greenhouse.io/synthetic/jobs/123456",
    "ashby": f"https://jobs.ashbyhq.com/synthetic/{UUID}/application",
    "lever": f"https://jobs.lever.co/synthetic/{UUID}/apply",
    "smartrecruiters": "https://jobs.smartrecruiters.com/synthetic/123456-role/apply?oga=true",
    "workday": "https://synthetic.wd1.myworkdayjobs.com/en-US/Careers/job/Anywhere/Role_R12345",
    "workable": "https://apply.workable.com/synthetic/j/ABCD1234/apply",
    "personio": "https://synthetic.jobs.personio.de/job/123456/apply?language=en",
    "teamtailor": "https://synthetic.teamtailor.com/jobs/123456-synthetic-role/applications/new",
    "recruitee": "https://synthetic.recruitee.com/o/synthetic-role/c/new",
    "pinpoint": f"https://synthetic.pinpointhq.com/en/postings/{UUID}/applications/new",
    "breezy": "https://synthetic.breezy.hr/p/abcdef123456-synthetic-role/apply",
    "gem": "https://jobs.gem.com/synthetic/abcdef123456",
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*_args, **_kwargs):
        pytest.fail("private-report tests must not connect")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def row(provider="greenhouse", *, region="us", disposition="review", visible=False):
    return report.PrivateLinkRow(provider, region, URLS[provider], disposition, visible)


def canonical(body):
    return json.dumps(body, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unb64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def encrypted(key, rows=None):
    if rows is None:
        rows = (row(),)
    return report.seal_private_link_report(report.recipient_public_key(key), rows, run_id=RUN, attempt=ATTEMPT)


def decrypt(key, envelope, *, run_id=RUN, attempt=ATTEMPT):
    return report.open_private_link_report(key, envelope, run_id=run_id, attempt=attempt)


def reject(function, *args, **kwargs):
    with pytest.raises(ValueError, match="^private link report rejected$") as err:
        function(*args, **kwargs)
    assert err.value.__cause__ is None


def test_twelve_exact_synthetic_routes_and_separate_labels_do_not_leak(capsys):
    key = report.generate_recipient_key()
    rows = tuple(row(provider, region="eu" if n % 2 else "us", disposition="review" if n % 3 == 0 else "employer_verified",
                     visible=bool(n % 2)) for n, provider in enumerate(URLS))
    a = encrypted(key, rows)
    b = encrypted(key, rows)
    assert a != b  # unique ephemeral public key, nonce and ciphertext per report
    assert decrypt(key, a) == decrypt(key, b) == rows
    assert set(json.loads(a)) == {"version", "purpose", "run_id", "attempt", "recipient", "ephemeral", "nonce", "ciphertext"}
    assert not any(url.encode() in a or url in repr(rows) for url in URLS.values())
    assert b"employer_verified" not in a and b"application_form_visible" not in a
    local_only = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    assert local_only not in a and b64(local_only).encode() not in a
    assert capsys.readouterr() == ("", "")
    assert decrypt(key, encrypted(key, ())) == ()


@pytest.mark.parametrize("value", [
    "https://boards.greenhouse.io/synthetic/jobs/123456?gh_jid=123456",
    "https://boards.greenhouse.io/embed/job_app?for=synthetic&token=123456",
    "https://job-boards.eu.greenhouse.io/embed/job_app?token=123456&for=synthetic&gh_jid=123456",
])
def test_known_exact_greenhouse_routes(value):
    key = report.generate_recipient_key()
    expected = (replace(row(), url=value),)
    assert decrypt(key, encrypted(key, expected)) == expected


@pytest.mark.parametrize("value", [
    "http://job-boards.greenhouse.io/synthetic/jobs/123456",
    "https://job-boards.greenhouse.io.evil.invalid/synthetic/jobs/123456",
    "https://evil.invalid/job-boards.greenhouse.io/synthetic/jobs/123456",
    "https://u:p@job-boards.greenhouse.io/synthetic/jobs/123456",
    "https://job-boards.greenhouse.io:443/synthetic/jobs/123456",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456#x",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456?token=private-synthetic-token",
    "https://job-boards.greenhouse.io/embed/job_app?for=synthetic&token=123456&unknown=secret",
    "https://job-boards.greenhouse.io/embed/job_app?for=synthetic&token=123456&token=123456",
    "https://job-boards.greenhouse.io/embed/job_app?for=synthetic&token=123456&gh_jid=77",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456?gh_jid=999999",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456?",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456/anything",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456/../",
    "https://job-boards.greenhouse.io/synthetic/jobs/%31%32%33",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456%2fapply",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456\\apply",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456\n",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456\x7f",
    "https://job-boards.greenhouse.io/synthetic/jobs/１２３",
    "https://job-boards.greenhouse.io/synthetic/jobs/123456?" + "a" * report.MAX_URL,
    "https://job-boards.greenhouse.io/synthetic",
    "https://[malformed/synthetic/jobs/123456",
])
def test_unsafe_or_ambiguous_routes_fail_without_echo(value):
    key = report.generate_recipient_key()
    reject(encrypted, key, (replace(row(), url=value),))


@pytest.mark.parametrize("changes", [
    {"provider": "unknown"}, {"provider": "lever"}, {"region": "worldwide"}, {"disposition": "sheet_delivered"},
    {"disposition": "verified_application_submitted"}, {"application_form_visible": 1}, {"application_form_visible": None},
])
def test_unknown_labels_and_wrong_provider_fail(changes):
    reject(encrypted, report.generate_recipient_key(), (replace(row(), **changes),))


@pytest.mark.parametrize("provider", tuple(URLS))
def test_each_provider_rejects_foreign_host_unknown_query_or_fragment(provider):
    key = report.generate_recipient_key()
    url = URLS[provider]
    foreign = url.replace("https://", "https://evil.invalid/", 1)
    query = url + ("&" if "?" in url else "?") + "secret=synthetic-not-a-report-field"
    for value in (foreign, query, url + "#untrusted-fragment"):
        reject(encrypted, key, (replace(row(provider), url=value),))


def test_workday_unrecognized_path_not_reported():
    key = report.generate_recipient_key()
    url = URLS["workday"].replace("/Anywhere/", "/Anywhere/unexpected/")
    reject(encrypted, key, (replace(row("workday"), url=url),))


def test_duplicate_and_large_inputs_held():
    key = report.generate_recipient_key()
    reject(encrypted, key, (row(), replace(row(), disposition="employer_verified")))
    reject(encrypted, key, (row(),) * (report.MAX_ROWS + 1))
    reject(encrypted, key, [row()])
    reject(encrypted, key, ({"url": URLS["greenhouse"], "description": "not a row"},))
    reject(decrypt, key, b"x" * (report.MAX_ENVELOPE_BYTES + 1))


def test_maximum_valid_record_count_roundtrips():
    key = report.generate_recipient_key()
    rows = tuple(replace(row(), url=f"https://job-boards.greenhouse.io/synthetic/jobs/{123456+n}")
                 for n in range(report.MAX_ROWS))
    envelope = encrypted(key, rows)
    assert len(envelope) <= report.MAX_ENVELOPE_BYTES and decrypt(key, envelope) == rows


def test_exact_expected_context_wrong_recipient_and_no_public_secret():
    key = report.generate_recipient_key()
    envelope = encrypted(key)
    reject(decrypt, report.generate_recipient_key(), envelope)
    reject(decrypt, key, envelope, run_id=RUN + 1)
    reject(decrypt, key, envelope, attempt=2)
    reject(decrypt, key, envelope, run_id=True)
    reject(report.seal_private_link_report, report.recipient_public_key(key), (row(),), run_id=RUN, attempt=True)


@pytest.mark.parametrize("name,value", [
    ("version", "private-link-report-v2"), ("purpose", "other"), ("run_id", RUN+1), ("attempt", True),
    ("recipient", b64(bytes(32))), ("ephemeral", b64(bytes(32))), ("nonce", b64(bytes(12))),
    ("ciphertext", "AA"), ("extra", "must-not-exist"),
])
def test_envelope_tampering_fail_closed(name, value):
    key = report.generate_recipient_key()
    body = json.loads(encrypted(key))
    body[name] = value
    reject(decrypt, key, canonical(body))


def test_altered_valid_context_still_fails_aead_and_noncanonical_json_rejected():
    key = report.generate_recipient_key()
    envelope = encrypted(key)
    body = json.loads(envelope)
    body["run_id"] = RUN + 1
    reject(decrypt, key, canonical(body), run_id=RUN+1)
    body = json.loads(envelope)
    raw = bytearray(unb64(body["ciphertext"]))
    raw[-1] ^= 1
    body["ciphertext"] = b64(raw)
    reject(decrypt, key, canonical(body))
    reject(decrypt, key, envelope + b"\n")
    reject(decrypt, key, envelope.replace(b'"attempt":1', b'"attempt":1,"attempt":1'))
    reject(decrypt, key, envelope[:-5])


@pytest.mark.parametrize("raw", [bytes(32), b"\x01" + bytes(31), (2**255-19).to_bytes(32, "little"), bytes(31) + b"\x80", bytes(31)])
def test_invalid_low_order_and_noncanonical_recipient_keys(raw):
    reject(report.seal_private_link_report, b64(raw), (row(),), run_id=RUN, attempt=ATTEMPT)


def test_malformed_recipient_wire_and_ephemeral_key_rejected():
    key = report.generate_recipient_key()
    public = report.recipient_public_key(key)
    for wire in (public + "=", public + "\n", "!" * 43, "".join([public[:-1], "/"])):
        reject(report.seal_private_link_report, wire, (row(),), run_id=RUN, attempt=ATTEMPT)
    body = json.loads(encrypted(key))
    for raw in (bytes(32), b"\x01" + bytes(31), (2**255-19).to_bytes(32, "little")):
        body["ephemeral"] = b64(raw)
        reject(decrypt, key, canonical(body))


def forged(public, plaintext):
    """Anyone can encrypt with the public key; reject even valid AEAD with bad schema."""
    ephemeral = X25519PrivateKey.generate()
    header = {"version": report.VERSION, "purpose": report.PURPOSE, "run_id": RUN, "attempt": ATTEMPT,
              "recipient": public, "ephemeral": report.recipient_public_key(ephemeral), "nonce": b64(bytes(12))}
    aad = canonical(header)
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(unb64(public)))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"JobSift/private-link-report/v1\0" + aad).derive(shared)
    encrypted = AESGCM(key).encrypt(bytes(12), plaintext, aad)
    return canonical({**header, "ciphertext": b64(encrypted)})


@pytest.mark.parametrize("change", [
    {"unknown": "NO_UNTRUSTED_ERROR_BODY"}, {"url": "https://evil.invalid/private"}, {"disposition": "sheet_delivered"},
    {"application_form_visible": 1}, {"region": "unknown"}, {"provider": "lever"},
])
def test_decrypt_revalidates_sender_schema_and_no_raw_error_echo(change):
    key = report.generate_recipient_key()
    valid = {"provider": "greenhouse", "region": "us", "url": URLS["greenhouse"], "disposition": "review", "application_form_visible": False}
    reject(decrypt, key, forged(report.recipient_public_key(key), canonical({"rows": [{**valid, **change}]})))


def test_valid_aead_but_bad_plaintext_duplicate_json_oversize_held():
    key = report.generate_recipient_key()
    public = report.recipient_public_key(key)
    reject(decrypt, key, forged(public, b'{"rows":[],"rows":[]}'))
    reject(decrypt, key, forged(public, b'{"rows":[]}\n'))
    reject(decrypt, key, forged(public, b"x" * (report.MAX_PAYLOAD_BYTES + 1)))
