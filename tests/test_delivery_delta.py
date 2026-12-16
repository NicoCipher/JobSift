import pytest

from job_scout.delivery_delta import reconcile

SCOPE = {"client_id": "test", "destination": "client-sheet://trial"}
LINK = "https://example.org/jobs/"


def sample():
    return {
        **SCOPE,
        "before": {**SCOPE, "links": [LINK + "1"]},
        "history": {**SCOPE, "links": [LINK + "2"]},
        "after": {
            **SCOPE,
            "links": [LINK + i for i in ("1/", "2", "3", "3?ref=x", "4")],
        },
        "confirmed": {**SCOPE, "links": [LINK + i for i in ("1", "2", "3", "3", "5")]},
    }


def test_only_new_visible_confirmations_count():
    assert reconcile(sample()) == {
        "new_links": [LINK + "3"],
        "unique_new": 1,
        "aliases_excluded": 0,
        "added_without_confirmation": 1,
        "confirmed_missing_from_sheet": 1,
        "confirmed_already_present": 1,
        "confirmed_reappearing": 1,
        "duplicate_rows_added": 1,
        "rows_removed": 0,
    }


def test_recovery_without_an_addition_counts_zero():
    data = sample()
    data["before"] = data["after"]
    assert reconcile(data)["unique_new"] == 0


@pytest.mark.parametrize("field", ["client_id", "destination"])
def test_mixed_scopes_fail_closed(field):
    data = sample()
    data["confirmed"][field] = "other"
    with pytest.raises(ValueError):
        reconcile(data)


def test_missing_history_fails_closed():
    data = sample()
    del data["history"]
    with pytest.raises(KeyError):
        reconcile(data)


def test_prior_provider_identity_and_query_reordering_are_excluded():
    data = sample()
    url = "https://jobs.lever.co/acme/11111111-aaaa-4444-9999-012345678901"
    data["history"]["links"].extend([url, LINK + "7?a=1&b=2"])
    for section in ("after", "confirmed"):
        data[section]["links"].extend([url + "/apply", LINK + "7?b=2&a=1"])
    assert reconcile(data)["aliases_excluded"] == 2
    assert reconcile(data)["new_links"] == [LINK + "3"]
