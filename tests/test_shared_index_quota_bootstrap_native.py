"""Independent bootstrap-marker race and crash proof on disposable stores."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
from test_postgres_integration import migration_database  # noqa: F401
from test_shared_index_quota_native import (
    DAY_CAP,
    floor,
    independent_quota_stores,  # noqa: F401
    scope,
    simultaneous,
)

from job_scout.storage.shared_index_quota import QuotaDenial


def _bootstrap(quota, run, current_floor):
    return quota.reserve(
        run, ordinal=0, source="headcountlabs", max_records=0, floor=current_floor,
        bootstrap=True, require_bootstrapped=True,
    )


def test_independent_bootstrap_race_holds_other_owner_until_confirmed(independent_quota_stores):  # noqa: F811
    first, second, _current, _repository = independent_quota_stores
    trusted = floor(records=1000, requests=20)
    first_run, second_run = scope(), scope()
    claims = simultaneous(
        lambda: _bootstrap(first, first_run, trusted),
        lambda: _bootstrap(second, second_run, trusted),
    )
    # Both had ample quota, but only a successful commit may authorize
    # the first analytical GET for this UTC day.
    assert sum(claim is not None for claim in claims) == 1
    winner = next(claim for claim in claims if claim is not None)
    assert winner.bootstrap
    assert second.diagnostics()["conservative_requests"] == 21
    assert _bootstrap(second, scope(), trusted) is None
    assert second.last_denial == QuotaDenial.BOOTSTRAP_HELD
    assert second.reserve(
        scope(), ordinal=0, source="headcountlabs", max_records=1,
        floor=trusted, require_bootstrapped=True,
    ) is None
    assert not second.settle(winner, actual_records=None, floor=trusted)
    assert _bootstrap(second, scope(), trusted) is None
    assert first.settle(winner, actual_records=0, floor=trusted)
    # The daily marker is ready; later guarded analytics is a different
    # separately charged attempt, not a second bootstrap.
    later = _bootstrap(second, scope(), trusted)
    assert later is not None and not later.bootstrap
    assert second.diagnostics()["conservative_requests"] == 22


def test_bootstrap_lost_commit_ack_blocks_new_day_until_carried_quota_fits(
    independent_quota_stores, monkeypatch,  # noqa: F811
):
    first, second, current, repository = independent_quota_stores
    original_connect = repository.connect
    original = scope(current[0])
    trusted = floor(current[0], requests=20)

    @contextmanager
    def committed_but_reply_lost():
        with original_connect() as connection:
            yield connection
        raise RuntimeError("synthetic bootstrap commit acknowledgement lost")

    with monkeypatch.context() as context:
        context.setattr(repository, "connect", committed_but_reply_lost)
        with pytest.raises(RuntimeError, match="commit acknowledgement lost"):
            _bootstrap(first, original, trusted)
    # No receipt was returned so no caller may send; the uncertainty
    # still holds the marker, despite abundant same-day request budget.
    assert _bootstrap(second, scope(), trusted) is None
    assert second.last_denial == QuotaDenial.BOOTSTRAP_HELD
    assert second.diagnostics()["pending_attempts"] == 1
    current[0] += timedelta(days=1)
    near = floor(current[0], requests=DAY_CAP - 1)
    assert _bootstrap(second, original, near) is None
    assert second.last_denial == QuotaDenial.RUN_WINDOW_EXPIRED
    assert _bootstrap(second, scope(current[0]), near) is None
    assert second.last_denial == QuotaDenial.DAILY_REQUEST_CAP
    assert second.diagnostics()["conservative_requests"] == DAY_CAP
    # A new day cannot cancel the unknown previous attempt. Monotonic
    # floors also cannot reopen admission by presenting a reduced value.
    assert _bootstrap(second, scope(current[0]), floor(current[0])) is None


def test_next_utc_day_new_bootstrap_retains_prior_unknown_attempt(independent_quota_stores):  # noqa: F811
    first, second, current, _repository = independent_quota_stores
    prior = _bootstrap(first, scope(), floor())
    assert prior is not None and prior.bootstrap
    current[0] += timedelta(days=1)
    trusted = floor(current[0], records=100, requests=30)
    new = _bootstrap(second, scope(current[0]), trusted)
    assert new is not None and new.bootstrap
    assert second.diagnostics()["pending_attempts"] == 2
    assert second.diagnostics()["conservative_requests"] == 32
    assert not second.settle(prior, actual_records=None, floor=trusted)
    assert _bootstrap(first, scope(current[0]), trusted) is None
    assert second.settle(
        new, actual_records=0, floor=trusted,
    )
    assert second.diagnostics()["pending_attempts"] == 1
    assert second.diagnostics()["conservative_requests"] == 32
    # Old-day confirmation cannot mark the new bootstrap ready (it
    # already is), nor reduce the carried/current-day request debit.
    assert first.settle(prior, actual_records=0, floor=trusted)
    assert second.diagnostics()["pending_attempts"] == 0
    assert second.diagnostics()["conservative_requests"] == 32


def test_bootstrap_rejects_missing_invalid_period_floor_and_keeps_legacy_guard_use(
    independent_quota_stores,  # noqa: F811
):
    first, second, current, repository = independent_quota_stores
    trusted = floor(current[0])
    with pytest.raises(ValueError, match="invalid shared quota bootstrap attempt"):
        _bootstrap(first, scope(), None)
    # No permit returned, no durable cursor, and thus no caller GET.
    with repository.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) AS n FROM source_discovery_cursors"
        ).fetchone()["n"] == 0
    invalid = (
        replace(trusted, day="2026-12-24"), replace(trusted, month="2026-11"),
        replace(trusted, records=-1), replace(trusted, requests=True),
    )
    for forged in invalid:
        with pytest.raises(ValueError, match="current provider usage floor unavailable"):
            _bootstrap(first, scope(), forged)
    assert first.diagnostics()["pending_attempts"] == 0
    # Omitted flags retain original isolated guard API, unrelated to
    # externally guarded source workflow policy.
    legacy = second.reserve(
        scope(), ordinal=0, source="headcountlabs", max_records=1, floor=trusted,
    )
    assert legacy is not None and not legacy.bootstrap
    assert second.settle(legacy, actual_records=1, floor=trusted)
    assert first.diagnostics()["conservative_records"] == 1
    assert first.diagnostics()["conservative_requests"] == 1
    # Old proof-only callers still work; mixing their marker-less
    # existing same-day charge with guarded bootstrap is held.
    with pytest.raises(ValueError, match="shared quota current-day bootstrap marker missing"):
        _bootstrap(first, scope(), trusted)
    assert first.diagnostics()["pending_attempts"] == 0
    assert first.diagnostics()["conservative_requests"] == 1
    assert first.diagnostics()["conservative_records"] == 1
