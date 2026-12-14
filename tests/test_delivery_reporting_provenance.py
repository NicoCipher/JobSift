from datetime import UTC, datetime, timedelta

import pytest

import test_delivery_profile_release_guards as helpers
from job_scout import delivery_profiles
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage import daily_batches, sqlite
from job_scout.storage.sqlite import SQLiteRepository


BEFORE_LAGOS_MIDNIGHT = datetime(2026, 12, 14, 22, 59, tzinfo=UTC)
AFTER_LAGOS_MIDNIGHT = BEFORE_LAGOS_MIDNIGHT + timedelta(minutes=2)


@pytest.fixture
def clock(monkeypatch):
    instant = [BEFORE_LAGOS_MIDNIGHT]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant[0].astimezone(tz) if tz else instant[0].replace(tzinfo=None)

    for module in (daily_batches, delivery_profiles, sqlite, helpers):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.delenv("JOBSIFT_STRICT_DELIVERY_BINDING", raising=False)
    return instant


def test_manual_only_sheet_link_uses_quota_without_a_jobsift_delivery(tmp_path, clock):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway, destination, profiles, profile = helpers.setup_profile(repo, quota=1)
    daily_batches.DailyBatchStore(repo)
    gateway.values.append(["Manual fixture", "Example", "https://example.com/manual"])
    assert profiles.public_status(profile, now=clock[0])["delivered_today"] == 0

    assert profiles.reconcile_destination_sheet(profile, gateway=gateway) == {
        "observed_links": 1,
        "newly_recorded_links": 1,
    }
    status = profiles.public_status(profile, now=clock[0])
    assert (status["delivered_today"], status["remaining_today"]) == (1, 0)
    with repo.connect() as c:
        observed = c.execute(
            "SELECT normalized_url,first_observed_at FROM destination_observed_links "
            "WHERE client_id=? AND destination=?",
            (profile.client_id, destination.logical_uri),
        ).fetchone()
        assert observed["normalized_url"] == "https://example.com/manual"
        assert observed["first_observed_at"] == clock[0].isoformat()
        assert c.execute("SELECT COUNT(*) FROM daily_batches").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


@pytest.mark.parametrize("seen_before_midnight", [False, True])
def test_exact_after_image_confirmation_is_not_original_append_day(tmp_path, clock, seen_before_midnight):
    class LostReplySheet(helpers.FakeSheet):
        sent_at = None
        sends = 0

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.sends += 1
            self.sent_at = clock[0]  # Test oracle; the production gateway has no such timestamp.
            super().append_table_rows(spreadsheet_id, tab, rows)
            raise OSError("simulated lost append reply after rows landed")

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway, destination, profiles, profile = helpers.setup_profile(
        repo, quota=1, gateway=LostReplySheet(),
    )
    job = helpers.make_job("lost-at-midnight", "Example")
    batch = helpers.prepare(repo, destination, [job])
    args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": gateway}
    assert finalize_daily_batch(**args).status == "failed"
    assert gateway.sent_at == BEFORE_LAGOS_MIDNIGHT
    assert len(gateway.values) == 2 and gateway.sends == 1
    assert profiles.public_status(profile, now=clock[0])["delivered_today"] == 0
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0

    if seen_before_midnight:
        assert profiles.reconcile_destination_sheet(profile, gateway=gateway)["newly_recorded_links"] == 1
        assert profiles.public_status(profile, now=clock[0])["delivered_today"] == 1

    clock[0] = AFTER_LAGOS_MIDNIGHT
    assert profiles.public_status(profile, now=clock[0])["delivered_today"] == 0
    guarded, observed, remaining = profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
    assert guarded.batch_id == batch.batch_id
    assert remaining == int(seen_before_midnight)
    assert observed == {"observed_links": 1, "newly_recorded_links": int(not seen_before_midnight)}
    assert finalize_daily_batch(**args).status == "delivered"
    assert len(gateway.values) == 2 and gateway.sends == 1
    assert profiles.public_status(profile, now=clock[0])["delivered_today"] == 1
    assert profiles.public_status(profile, now=BEFORE_LAGOS_MIDNIGHT)["delivered_today"] == int(
        seen_before_midnight,
    )

    with repo.connect() as c:
        stored = c.execute(
            "SELECT delivered_at FROM daily_batches WHERE batch_id=?", (batch.batch_id,),
        ).fetchone()
        observed = c.execute("SELECT first_observed_at FROM destination_observed_links").fetchone()
        exports = c.execute("SELECT exported_at FROM exports").fetchall()
        assert stored["delivered_at"] == AFTER_LAGOS_MIDNIGHT.isoformat()
        assert observed["first_observed_at"] == (
            BEFORE_LAGOS_MIDNIGHT if seen_before_midnight else AFTER_LAGOS_MIDNIGHT
        ).isoformat()
        assert [row["exported_at"] for row in exports] == [AFTER_LAGOS_MIDNIGHT.isoformat()]
