from dataclasses import asdict

import pytest

from job_scout.offline_board_root_intake import intake_board_roots
from job_scout.target_universe import HistoricalLink, derive_link

GH = "https://job-boards.greenhouse.io"
GH_EU = "https://job-boards.eu.greenhouse.io"
LV = "https://jobs.lever.co"
LV_EU = "https://jobs.eu.lever.co"


def intake(*urls, static=frozenset(), admitted=frozenset()):
    return intake_board_roots(urls, static_identities=static, admitted_identities=admitted)


def test_normalizes_only_host_alias_and_trailing_slash_without_losing_spelling():
    result = intake(
        f"{GH}/fixture-Mixed_9",
        "https://BOARDS.GREENHOUSE.IO/fixture-Mixed_9/",
        f"{GH}/fixture-Mixed_9/",
    )
    seed, = result.seeds
    assert seed.occurrences == 3
    assert seed.root.registry_identity == "greenhouse:fixture-Mixed_9"
    assert seed.root.canonical_url == f"{GH}/fixture-Mixed_9"
    assert seed.disposition == "unverified_probe_only"
    assert seed.registry_status == "unlisted"
    assert result.rejected == {}


def test_exact_static_admitted_and_both_are_classifications_not_new_candidates():
    static = {"greenhouse:fixture-known", "lever:eu:fixture-dual"}
    admitted = {"lever:global:fixture-known", "lever:eu:fixture-dual"}
    result = intake(
        f"{GH}/fixture-known",
        f"{LV}/fixture-known/",
        f"{LV_EU}/fixture-dual",
        f"{LV}/fixture-dual",
        static=static,
        admitted=admitted,
    )
    status = {s.root.registry_identity: (s.registry_status, s.disposition) for s in result.seeds}
    assert status == {
        "greenhouse:fixture-known": ("static", "already_listed"),
        "lever:global:fixture-known": ("admitted", "already_listed"),
        "lever:eu:fixture-dual": ("static_and_admitted", "already_listed"),
        "lever:global:fixture-dual": ("unlisted", "unverified_probe_only"),
    }
    assert static == {"greenhouse:fixture-known", "lever:eu:fixture-dual"}
    assert admitted == {"lever:global:fixture-known", "lever:eu:fixture-dual"}


def test_greenhouse_eu_is_preserved_but_held_and_distinct_from_global():
    eu_only = intake(
        "https://boards.eu.greenhouse.io/fixture-east/",
        static={"greenhouse:fixture-east"},
    )
    eu, = eu_only.seeds
    assert eu.root.instance == "eu"
    assert eu.root.canonical_url == f"{GH_EU}/fixture-east"
    assert eu.root.registry_identity == "greenhouse:fixture-east"
    assert eu.registry_status == "static"
    assert eu.disposition == "hold_greenhouse_eu"
    both = intake(f"{GH}/fixture-east", eu.root.canonical_url)
    assert {s.root.instance for s in both.seeds} == {"global", "eu"}
    assert {s.disposition for s in both.seeds} == {"hold_greenhouse_instance_conflict"}


def test_case_variants_hold_instead_of_guessing_equivalence_or_probing_twice():
    a, b = f"{LV_EU}/fixture-Mixed", f"{LV_EU}/fixture-mixed"
    result = intake(a, b, admitted={"lever:eu:fixture-Mixed"})
    assert asdict(result) == asdict(intake(b, a, admitted={"lever:eu:fixture-Mixed"}))
    assert {s.root.registry_identity for s in result.seeds} == {
        "lever:eu:fixture-Mixed", "lever:eu:fixture-mixed",
    }
    assert {s.disposition for s in result.seeds} == {"hold_casing_conflict"}
    only, = intake(b, static={"lever:eu:fixture-Mixed"}).seeds
    assert only.disposition == "hold_casing_conflict"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("", "invalid_url"),
        (" jobs.lever.co/fixture-site", "invalid_url"),
        ("jobs.lever.co/fixture-site", "invalid_url"),
        ("http://jobs.lever.co/fixture-site", "invalid_url"),
        ("https://[bad/fixture-site", "invalid_url"),
        ("https://jobs.lever.co@redirect.example/fixture-site", "invalid_url"),
        ("https://user:password@jobs.lever.co/fixture-site", "invalid_url"),
        ("https://jobs.lever.co/fixture-site?redirect=https://example.invalid", "invalid_url"),
        ("https://jobs.lever.co/fixture-site#", "invalid_url"),
        ("https://jobs.lever.co/fixture-site\n", "invalid_url"),
        ("https://jobs.lev\ter.co/fixture-site", "invalid_url"),
        ("https://jobs.lever.co/fixture-ö", "invalid_url"),
        ("https://jobs.lever.co\\/fixture-site", "invalid_url"),
        ("https://jobs.lever.co:443/fixture-site", "unsupported_host"),
        ("https://jobs.lever.co./fixture-site", "unsupported_host"),
        ("https://jobs.lever.co.example.test/fixture-site", "unsupported_host"),
        ("https://example.test/careers", "unsupported_host"),
        ("https://api.lever.co/v0/postings/fixture-site", "unsupported_host"),
        ("https://boards-api.greenhouse.io/v1/boards/fixture-site", "unsupported_host"),
        ("https://jobs.ashbyhq.com/fixture-site", "unsupported_host"),
        ("https://jobs.lever.co/", "not_board_root"),
        ("https://jobs.lever.co//fixture-site", "not_board_root"),
        ("https://jobs.lever.co/fixture-site//", "not_board_root"),
        ("https://jobs.lever.co/../fixture-site", "not_board_root"),
        ("https://jobs.lever.co/fixture%2fsite", "not_board_root"),
        ("https://jobs.lever.co/%66ixture-site", "not_board_root"),
        ("https://jobs.lever.co/fixture-site/9cc1c31b-ced9-4e77-81f9-407c9cda44b4", "not_board_root"),
        ("https://boards.greenhouse.io/fixture-site/jobs/123", "not_board_root"),
        ("https://boards.greenhouse.io/fixture-site/jobs", "not_board_root"),
    ],
)
def test_rejects_nonroot_urls_without_copying_them_into_the_report(url, reason):
    result = intake(url)
    assert not result.seeds
    assert result.rejected == {reason: 1}


@pytest.mark.parametrize(
    ("root", "posting"),
    [
        (f"{GH}/fixture-Token", f"{GH}/fixture-Token/jobs/123"),
        (f"{LV}/fixture-Token", f"{LV}/fixture-Token/9cc1c31b-ced9-4e77-81f9-407c9cda44b4"),
        (f"{LV_EU}/fixture-Token", f"{LV_EU}/fixture-Token/9cc1c31b-ced9-4e77-81f9-407c9cda44b4"),
    ],
)
def test_intake_matches_posting_identity_without_relaxing_the_posting_parser(root, posting):
    seed, = intake(root).seeds
    assert derive_link(HistoricalLink(sheet="Fixture", row=1, order=0, url=root)).identity is None
    derived = derive_link(HistoricalLink(sheet="Fixture", row=2, order=1, url=posting))
    assert derived.identity == seed.root.registry_identity
    assert intake(posting).rejected == {"not_board_root": 1}


def test_extended_intake_deduplicates_sheet_and_backlog_using_posting_ids():
    ashby = "https://jobs.ashbyhq.com/Fixture"
    smart = "https://jobs.smartrecruiters.com/Fixture"
    result = intake_board_roots(
        [ashby, ashby + "/", smart, smart.lower(), smart + ".test", smart + "/123"],
        static_identities={"smartrecruiters:fixture"},
        admitted_identities=set(),
        extended=True,
    )
    assert result.rejected == {"not_board_root": 2}
    assert [(s.root.registry_identity, s.occurrences, s.disposition) for s in result.seeds] == [
        ("ashby:Fixture", 2, "unverified_probe_only"),
        ("smartrecruiters:fixture", 2, "already_listed"),
    ]
    for seed, posting in zip(
        result.seeds,
        [ashby + "/9cc1c31b-ced9-4e77-81f9-407c9cda44b4", smart + "/123-role"],
        strict=True,
    ):
        link = HistoricalLink(sheet="Fixture", row=1, order=0, url=posting)
        assert derive_link(link).identity == seed.root.registry_identity


def test_extended_ashby_holds_ambiguous_spelling():
    result = intake_board_roots(
        ["https://jobs.ashbyhq.com/Fixture"],
        static_identities=set(),
        admitted_identities={"ashby:fixture"},
        extended=True,
    )
    assert result.seeds[0].disposition == "hold_casing_conflict"


def test_discover_roots_from_recurring_posting_exports():
    from job_scout.offline_board_root_intake import discover_board_roots

    result = discover_board_roots(
        [
            f"{GH}/fixture",
            "https://boards.greenhouse.io/fixture/jobs/123",
            "https://jobs.ashbyhq.com/Fixture/9cc1c31b-ced9-4e77-81f9-407c9cda44b4",
            "https://jobs.smartrecruiters.com/Fixture/123-role",
            "https://jobs.ashbyhq.com/Fixture/unknown",
            "https://jobs.ashbyhq.com/Fixture",
            f"{LV_EU}/",
            f"{GH}/other/jobs/123?tracker=x",
            f"{GH}/invalid/careers",
        ],
        static_identities={"greenhouse:fixture"},
        admitted_identities=set(),
    )
    assert result.rejected == {"invalid_url": 1, "not_board_root": 3}
    assert [(s.root.registry_identity, s.occurrences, s.disposition) for s in result.seeds] == [
        ("ashby:Fixture", 2, "unverified_probe_only"),
        ("greenhouse:fixture", 2, "already_listed"),
        ("smartrecruiters:fixture", 1, "unverified_probe_only"),
    ]
