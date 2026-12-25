"""Synthetic exact YubHub form-only private display, no live transport."""

import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_yubhub_isolated_diagnostic import CANARY, exercise, row

from job_scout.private_link_report import (
    PrivateLinkRow,
    open_private_link_report,
    recipient_public_key,
    seal_private_link_report,
)
from job_scout.yubhub_private_report import open_yubhub_private_report, seal_yubhub_fixture_report

KEY = X25519PrivateKey.from_private_bytes(bytes(range(32)))
PUBLIC = recipient_public_key(KEY)
RUN = 987654321


def seal(diagnostic):
    return seal_yubhub_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1)


def test_actual_fixture_selected_exact_forms_and_required_credit_only():
    result, calls = exercise([row(n) for n in (1, 5, 6, 7, 8)])
    encrypted = seal(result)
    assert encrypted is not None
    rows = open_yubhub_private_report(KEY, encrypted, run_id=RUN, attempt=1)
    assert len(rows) == 2 and len(calls) == 6
    assert {r.url for r in rows} == {
        str(req.url) for req in calls if req.url.host == "jobs.smartrecruiters.com"
    }
    assert all(
        r.source == "yubhub"
        and r.attribution == "Data by YubHub"
        and r.attribution_url == "https://yubhub.co"
        and r.region == "us"
        and r.application_form_visible is True
        for r in rows
    )
    assert CANARY.encode() not in encrypted
    assert all(r.url not in repr(rows) and r.url.encode() not in encrypted for r in rows)
    with pytest.raises(ValueError):
        open_private_link_report(KEY, encrypted, run_id=RUN, attempt=1)
    hcl = seal_private_link_report(
        PUBLIC,
        (PrivateLinkRow(rows[0].provider, "us", rows[0].url, "employer_verified", True),),
        run_id=RUN,
        attempt=1,
    )
    with pytest.raises(ValueError):
        open_yubhub_private_report(KEY, hcl, run_id=RUN, attempt=1)


def test_mixed_exact_partition_and_credit():
    result, calls = exercise(
        [row(1), row(1), row(2), row(3), row(4), row(5, source_url=None), row(6, title="Nurse")]
    )
    assert len(calls) == 5
    assert seal(result) is not None


@pytest.mark.parametrize(
    "scenario", ["form_closed", "form_rate", "no_form", "unknown", "rate", "form_cookie"]
)
def test_no_unproven_or_unknown_form_display(scenario):
    result, _ = exercise([row(1)], scenario=scenario)
    assert seal(result) is None


def test_schema_only_and_malformed_hold():
    schema, calls = exercise([row(1)], mode="schema")
    result, _ = exercise([row(1)])
    assert not calls and seal(schema) is None
    assert seal(replace(schema, selected=result.selected)) is None
    malformed, _ = exercise([None, row(1)])
    assert seal(malformed) is None


@pytest.mark.parametrize(
    "field,bad",
    [
        ("attribution", "other"),
        ("attribution_url", "https://yubhub.co/?secret=bad"),
        ("attribution_url", "https://foreign.invalid"),
        ("source", "pegel"),
        ("provider", "ashby"),
        ("region", "eu"),
        ("form_visible", False),
        ("form_visible", 1),
        ("url", "https://foreign.invalid"),
        ("url", "https://jobs.smartrecruiters.com/Synthetic/700000000001-software-role?secret=bad"),
    ],
)
def test_invalid_row_held(field, bad):
    result, _ = exercise([row(1)])
    assert seal(replace(result, selected=(replace(result.selected[0], **{field: bad}),))) is None


@pytest.mark.parametrize(
    "patch",
    [
        {"raw_record_count_known": False},
        {"mode": "schema"},
        {"schema_version": "v1"},
        {"scope": "DE"},
        {"source": "pegel"},
        {"raw_records": 2},
        {"fixture_strong_matches": 2},
        {"fixture_visible_forms": 2},
        {"employer_requests": 1},
        {"employer_requests": 6},
        {"delivery_authorized": True},
        {"partial_shape_counts": {"object": 1, "id_string": 1}},
        {"dispositions": {"fixture_strong_match": 12, "visible_application_controls": 12}},
        {"dispositions": {"fixture_strong_match": 1, "form_controls_unproven": 1}},
        {
            "dispositions": {
                "fixture_strong_match": 1,
                "visible_application_controls": 1,
                "form_rate_limited": 1,
            }
        },
    ],
)
def test_impossible_scope_shape_count_or_status_held(patch):
    result, _ = exercise([row(1)])
    assert seal(replace(result, report={**result.report, **patch})) is None


def test_aead_pin_and_cross_source():
    result, _ = exercise([row(1)])
    encrypted = seal(result)
    assert encrypted
    for run, attempt, key in [
        (RUN + 1, 1, KEY),
        (RUN, 2, KEY),
        (RUN, 1, X25519PrivateKey.from_private_bytes(bytes([17]) * 32)),
    ]:
        with pytest.raises(ValueError):
            open_yubhub_private_report(key, encrypted, run_id=run, attempt=attempt)
    for field, value in [
        ("source", "pegel"),
        ("version", "private-index-link-report-v1"),
        ("region", "DE"),
        ("purpose", "unknown"),
    ]:
        forged = json.loads(encrypted)
        forged[field] = value
        with pytest.raises(ValueError):
            open_yubhub_private_report(KEY, json.dumps(forged).encode(), run_id=RUN, attempt=1)


def test_shape_cannot_claim_strong_without_typed_id_and_official_url():
    result, _ = exercise([row(1)])
    for field in ("id", "source_url"):
        shape = dict(result.report["partial_shape_counts"])
        del shape[field + "_string"]
        shape[field + "_null"] = 1
        assert (
            seal(replace(result, report={**result.report, "partial_shape_counts": shape})) is None
        )


@pytest.mark.parametrize(
    "provider,url",
    [
        ("greenhouse", "https://job-boards.greenhouse.io/fixture/jobs/1"),
        (
            "workday",
            "https://fixture.wd1.myworkdayjobs.com/en-US/External/job/Remote/Software-Engineer_R1",
        ),
        ("smartrecruiters", "https://jobs.smartrecruiters.com/fixture.dot/123-a/apply"),
        ("lever", "https://jobs.lever.co/fixture.dot/123e4567-e89b-12d3-a456-426614174000/apply"),
    ],
)
def test_safe_display_url_not_sufficient_for_actual_supported_form(provider, url):
    result, _ = exercise([row(1)])
    forged = replace(result, selected=(replace(result.selected[0], provider=provider, url=url),))
    assert seal(forged) is None


@pytest.mark.parametrize("canonical_form", [False, True])
def test_actual_lever_exact_form_route(canonical_form):
    from datetime import timedelta

    import httpx
    from test_yubhub_isolated_diagnostic import NOW

    from job_scout.yubhub_isolated_diagnostic import YubHubDiagnosticFixture

    posting = "123e4567-e89b-12d3-a456-426614174000"
    vacancy = f"https://jobs.lever.co/fixturecompany/{posting}"
    application = vacancy if canonical_form else vacancy + "/apply"
    calls = []

    def exact_index(request):
        return httpx.Response(200, json={"data": {"jobs": [row(1, source_url=vacancy)]}})

    def employer(request):
        calls.append(str(request.url))
        if request.url.host == "api.lever.co":
            return httpx.Response(
                200,
                json={
                    "id": posting,
                    "text": "Backend Software Engineer",
                    "hostedUrl": vacancy,
                    "applyUrl": application,
                    "country": "US",
                    "workplaceType": "remote",
                    "descriptionPlain": "Fully remote in the United States. Build and maintain backend APIs.",
                    "categories": {"location": "Remote, United States"},
                    "createdAt": int((NOW - timedelta(hours=1)).timestamp() * 1000),
                },
            )
        assert str(request.url) == application
        return httpx.Response(
            200,
            text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
            headers={"Content-Type": "text/html"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(exact_index), trust_env=False) as index,
        httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as employer_client,
    ):
        result = YubHubDiagnosticFixture().run(
            mode="proof", enabled=True, index_client=index, employer_client=employer_client, now=NOW
        )
    assert len(calls) == 2
    encrypted = seal(result)
    assert encrypted is not None
    assert open_yubhub_private_report(KEY, encrypted, run_id=RUN, attempt=1)[0].url == application


def test_receiver_rejects_four_visible_rows_even_with_valid_aead():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from job_scout.private_link_report import _b64, _derive, _json
    from job_scout.yubhub_private_report import _binding

    ephemeral = X25519PrivateKey.from_private_bytes(bytes([55]) * 32)
    nonce = bytes(range(12))
    header = {
        **_binding(RUN, 1),
        "recipient": PUBLIC,
        "ephemeral": recipient_public_key(ephemeral),
        "nonce": _b64(nonce),
    }
    rows = [
        {
            "provider": "smartrecruiters",
            "source": "yubhub",
            "region": "us",
            "url": f"https://jobs.smartrecruiters.com/fixture/{n}-role/apply",
            "attribution": "Data by YubHub",
            "attribution_url": "https://yubhub.co",
            "disposition": "employer_verified",
            "application_form_visible": True,
        }
        for n in range(1, 5)
    ]
    aad = _json(header)
    ciphertext = AESGCM(_derive(ephemeral, KEY.public_key(), aad)).encrypt(
        nonce, _json({"rows": rows}), aad
    )
    with pytest.raises(ValueError):
        open_yubhub_private_report(
            KEY, _json({**header, "ciphertext": _b64(ciphertext)}), run_id=RUN, attempt=1
        )
