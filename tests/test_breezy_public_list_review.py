from datetime import UTC, datetime, timedelta

import pytest

from validation.breezy_public_list_v1.review import reviewed_public_ids

NOW = datetime(2026, 12, 15, 2, tzinfo=UTC)
A, B, C = "fe0000000001", "fe0000000002", "fe0000000003"
ROOT = "https://fixture-board.breezy.hr/"


def check(**changes):
    args = {
        "board": "fixture-board",
        "shortlisted": [A, B, C],
        "observed_at": NOW,
        "now": NOW,
        "response_url": ROOT,
        "status": 200,
        "redirected": False,
        "bounded_complete": True,
        "visible_openings": [
            f"/p/{A}-eligible",
            f"{ROOT}p/{A}-repeated-region",
            f"{ROOT}p/{B}",
            f"https://elsewhere.breezy.hr/p/{C}",
            f"/p/{C}/apply",
            f"//fixture-board.breezy.hr/p/{C}",
            f"/p/{C}-bad?private=1",
        ],
    }
    return reviewed_public_ids(**(args | changes))


def test_one_visible_snapshot_confirms_multiple_exact_board_ids_without_duplicates():
    assert check() == {A, B}


def test_a_working_detail_or_application_path_is_not_listing_evidence():
    assert check(visible_openings=[f"/p/{A}/apply", f"/p/{B}/apply"]) == set()


@pytest.mark.parametrize("changes", [
    {"status": 429},
    {"redirected": True},
    {"bounded_complete": False},
    {"response_url": ROOT + "json"},
    {"response_url": ROOT + f"p/{A}"},
    {"response_url": ROOT + "?department=engineering"},
    {"observed_at": NOW - timedelta(minutes=5, microseconds=1)},
    {"observed_at": NOW + timedelta(seconds=1)},
    {"observed_at": NOW.replace(tzinfo=None)},
    {"shortlisted": [A] * 9},
    {"visible_openings": [f"/p/{A}"] * 1501},
])
def test_ambiguous_or_excess_evidence_never_grants_a_positive(changes):
    assert check(**changes) == set()
