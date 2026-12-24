"""Persistent per-client delivery controls.

A delivery profile binds one registered client-owned destination to the
operator-controlled quota and delivery behaviour. Sourcing remains independent;
profiles decide how much of the fresh shared inventory may be delivered.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from job_scout.delivery_destinations import ClientSheetDestinationStore, logical_destination
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.normalization.core import canonicalize_url

PROFILE_SCHEMA = """
CREATE TABLE IF NOT EXISTS client_delivery_profiles (
  client_id TEXT NOT NULL,
  destination_id TEXT NOT NULL,
  sourcing_plan_id TEXT NOT NULL,
  daily_quota INTEGER NOT NULL CHECK(daily_quota >= 1 AND daily_quota <= 2000),
  status TEXT NOT NULL CHECK(status IN ('active','paused')),
  delivery_mode TEXT NOT NULL CHECK(delivery_mode IN ('review','auto')),
  timezone TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(client_id, destination_id)
);
CREATE INDEX IF NOT EXISTS ix_client_delivery_profiles_status
  ON client_delivery_profiles(status, client_id, destination_id);
"""


# Only the frozen application URL contributes to the delivered-link count. Keep the
# original row if its JSON cannot be safely projected, including Python-valid
# values (e.g. an escaped NUL in an unrelated description) unsupported by JSONB.
_DELIVERED_ROWS_SQL = """
SELECT i.export_row_json FROM daily_batch_items i
JOIN daily_batches b ON b.batch_id=i.batch_id
WHERE b.client_id=? AND b.destination=? AND b.status='delivered'
AND b.delivered_at>=? AND b.delivered_at<?
"""
_POSTGRES_DELIVERED_ROWS_SQL = """
SELECT CASE
    WHEN jsonb_typeof(decoded.payload) = 'object'
      AND jsonb_typeof(decoded.payload->'Job Link') = 'string'
    THEN jsonb_build_object('Job Link', decoded.payload->'Job Link')::text
    ELSE i.export_row_json
END AS export_row_json
FROM daily_batch_items i
JOIN daily_batches b ON b.batch_id=i.batch_id
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(i.export_row_json, 'jsonb')
        THEN i.export_row_json::jsonb END AS payload
    OFFSET 0
) decoded
WHERE b.client_id=? AND b.destination=? AND b.status='delivered'
AND b.delivered_at>=? AND b.delivered_at<?
"""


def frozen_delivered_links(connection, *, client_id: str, destination: str,
                           start: datetime, end: datetime) -> set[str]:
    """Read frozen canonical link identities without transferring unused descriptions."""
    links = set()
    for row in connection.execute(
        _POSTGRES_DELIVERED_ROWS_SQL
        if getattr(connection, "is_postgres", False) else _DELIVERED_ROWS_SQL,
        (client_id, destination, start.isoformat(), end.isoformat()),
    ).fetchall():
        export = json.loads(row["export_row_json"])
        link = str(export.get("Job Link", "")).strip()
        if link:
            links.add(canonicalize_url(link))
    return links


class ClientDeliveryProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    client_id: str
    destination_id: str
    sourcing_plan_id: str
    daily_quota: int = Field(ge=1, le=2000)
    status: Literal["active", "paused"] = "paused"
    delivery_mode: Literal["review", "auto"] = "review"
    timezone: str = "Africa/Lagos"
    created_at: datetime
    updated_at: datetime

    @field_validator("client_id", "destination_id", "sourcing_plan_id")
    @classmethod
    def nonblank_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("profile identifiers must not be blank")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("timezone must not be blank")
        ZoneInfo(value)
        return value

    @model_validator(mode="after")
    def aware_timestamps(self) -> ClientDeliveryProfile:
        if self.created_at.tzinfo is None or self.updated_at.tzinfo is None:
            raise ValueError("profile timestamps require timezone")
        return self


def delivery_profile_control_id(client_id: str, destination_id: str) -> str:
    """Return a stable non-identifying operator handle for public controls."""
    payload = f"jobsift-delivery-profile-v1\0{client_id}\0{destination_id}".encode()
    return sha256(payload).hexdigest()[:16]


class PendingReviewBatchConflict(BatchConflict):
    """An incompatible batch must be resolved before changing delivery mode."""


class ClientDeliveryProfileStore:
    def __init__(self, repository):
        self.repository = repository
        if getattr(repository, "initialized_only", False) is not True:
            with repository.connect() as connection:
                connection.executescript(PROFILE_SCHEMA)

    @staticmethod
    def _from_row(row) -> ClientDeliveryProfile:
        return ClientDeliveryProfile(
            client_id=row["client_id"],
            destination_id=row["destination_id"],
            sourcing_plan_id=row["sourcing_plan_id"],
            daily_quota=row["daily_quota"],
            status=row["status"],
            delivery_mode=row["delivery_mode"],
            timezone=row["timezone"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def get(self, client_id: str, destination_id: str) -> ClientDeliveryProfile:
        with self.repository.connect() as connection:
            row = connection.execute(
                "SELECT * FROM client_delivery_profiles "
                "WHERE client_id=? AND destination_id=?",
                (client_id, destination_id),
            ).fetchone()
        if row is None:
            raise BatchConflict("client delivery profile not found")
        return self._from_row(row)

    def get_by_control_id(self, control_id: str) -> ClientDeliveryProfile:
        value = control_id.strip().casefold()
        if len(value) != 16 or any(ch not in "0123456789abcdef" for ch in value):
            raise BatchConflict("invalid delivery profile control ID")
        matches = [
            profile
            for profile in self.list()
            if delivery_profile_control_id(
                profile.client_id, profile.destination_id
            ) == value
        ]
        if len(matches) != 1:
            raise BatchConflict("delivery profile control ID was not found uniquely")
        return matches[0]

    def list(self, client_id: str | None = None) -> tuple[ClientDeliveryProfile, ...]:
        with self.repository.connect() as connection:
            if client_id is None:
                rows = connection.execute(
                    "SELECT * FROM client_delivery_profiles "
                    "ORDER BY client_id,destination_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM client_delivery_profiles WHERE client_id=? "
                    "ORDER BY destination_id",
                    (client_id,),
                ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def active(self) -> tuple[ClientDeliveryProfile, ...]:
        with self.repository.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM client_delivery_profiles WHERE status='active' "
                "ORDER BY client_id,destination_id"
            ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    @staticmethod
    def guard_auto_mode_transition(
        connection, client_id: str, destination_id: str, delivery_mode: str
    ) -> None:
        """Check the destination's unresolved batches under the caller's write lock.

        Review preparation takes the same lock and re-reads the stored mode,
        so neither ordering can leave a newly stranded review batch.
        """
        if delivery_mode != "auto":
            return
        current = connection.execute(
            "SELECT delivery_mode FROM client_delivery_profiles "
            "WHERE client_id=? AND destination_id=?",
            (client_id, destination_id),
        ).fetchone()
        if current is not None and current["delivery_mode"] == "auto":
            return
        has_batches = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_batches'"
        ).fetchone()
        if has_batches is None:
            return
        batches = connection.execute(
            "SELECT request_json FROM daily_batches "
            "WHERE client_id=? AND destination=? AND status!='delivered' "
            "AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL)",
            (client_id, logical_destination(destination_id)),
        )
        for row in batches:
            try:
                request = DailyBatchRequest.model_validate_json(row["request_json"])
            except ValidationError:
                raise BatchConflict(
                    "Cannot switch to automatic delivery until the unresolved batch "
                    "record can be verified."
                ) from None
            if request.include_needs_review:
                raise PendingReviewBatchConflict(
                    "Cannot switch to automatic delivery while a review-mode batch "
                    "is unresolved. Release the reviewed batch, discard it if "
                    "unpublished, or reconcile an uncertain Sheet write, then retry."
                )

    @staticmethod
    def _select(connection, client_id: str, destination_id: str):
        return connection.execute(
            "SELECT * FROM client_delivery_profiles WHERE client_id=? AND destination_id=?",
            (client_id, destination_id),
        ).fetchone()

    @classmethod
    def write_prepared(cls, connection, value: ClientDeliveryProfile) -> None:
        """Write a checked profile in the caller's transaction and write lock."""
        row = connection.execute(
            "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?",
            (value.client_id, value.destination_id),
        ).fetchone()
        if row is None:
            raise BatchConflict("client sheet destination not found")
        destination = ClientSheetDestinationStore._from_row(row)
        if destination.purpose != "verified":
            raise BatchConflict("ordinary delivery profile requires a verified destination")
        if value.status == "active" and destination.status != "ready":
            raise BatchConflict("active profile requires a ready delivery destination")

        cls.guard_auto_mode_transition(
            connection, value.client_id, value.destination_id, value.delivery_mode
        )
        connection.execute(
            "INSERT INTO client_delivery_profiles "
            "(client_id,destination_id,sourcing_plan_id,daily_quota,status,"
            "delivery_mode,timezone,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(client_id,destination_id) DO UPDATE SET "
            "sourcing_plan_id=excluded.sourcing_plan_id,"
            "daily_quota=excluded.daily_quota,"
            "status=excluded.status,"
            "delivery_mode=excluded.delivery_mode,"
            "timezone=excluded.timezone,"
            "updated_at=excluded.updated_at",
            (
                value.client_id,
                value.destination_id,
                value.sourcing_plan_id,
                value.daily_quota,
                value.status,
                value.delivery_mode,
                value.timezone,
                value.created_at.isoformat(),
                value.updated_at.isoformat(),
            ),
        )

    def upsert(
        self,
        *,
        client_id: str,
        destination_id: str,
        sourcing_plan_id: str,
        daily_quota: int,
        status: Literal["active", "paused"],
        delivery_mode: Literal["review", "auto"],
        timezone: str,
    ) -> ClientDeliveryProfile:
        # Initialize the destination schema before acquiring the common write lock.
        ClientSheetDestinationStore(self.repository)
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            value = ClientDeliveryProfile(
                client_id=client_id,
                destination_id=destination_id,
                sourcing_plan_id=sourcing_plan_id,
                daily_quota=daily_quota,
                status=status,
                delivery_mode=delivery_mode,
                timezone=timezone,
                created_at=now,
                updated_at=now,
            )
            existing = self._select(connection, value.client_id, value.destination_id)
            if existing is not None:
                value = value.model_copy(
                    update={"created_at": datetime.fromisoformat(existing["created_at"])}
                )
            self.write_prepared(connection, value)
        return value

    def update_controls(
        self,
        profile: ClientDeliveryProfile,
        *,
        daily_quota: int | None = None,
        status: Literal["active", "paused"] | None = None,
        delivery_mode: Literal["review", "auto"] | None = None,
        timezone: str | None = None,
    ) -> ClientDeliveryProfile:
        ClientSheetDestinationStore(self.repository)
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select(connection, profile.client_id, profile.destination_id)
            if row is None:
                raise BatchConflict("client delivery profile not found")
            current = self._from_row(row)
            value = ClientDeliveryProfile(
                client_id=current.client_id,
                destination_id=current.destination_id,
                sourcing_plan_id=current.sourcing_plan_id,
                daily_quota=daily_quota if daily_quota is not None else current.daily_quota,
                status=status if status is not None else current.status,
                delivery_mode=delivery_mode if delivery_mode is not None else current.delivery_mode,
                timezone=timezone if timezone is not None else current.timezone,
                created_at=current.created_at,
                updated_at=datetime.now(UTC),
            )
            self.write_prepared(connection, value)
        return value

    def public_status(
        self,
        profile: ClientDeliveryProfile,
        *,
        now: datetime | None = None,
    ) -> dict[str, object]:
        delivered = self.delivered_today(profile, now=now)
        return {
            "profile_id": delivery_profile_control_id(
                profile.client_id, profile.destination_id
            ),
            "daily_quota": profile.daily_quota,
            "status": profile.status,
            "delivery_mode": profile.delivery_mode,
            "timezone": profile.timezone,
            "delivered_today": delivered,
            "remaining_today": max(0, profile.daily_quota - delivered),
        }

    def set_status(
        self,
        client_id: str,
        destination_id: str,
        status: Literal["active", "paused"],
    ) -> ClientDeliveryProfile:
        return self.update_controls(self.get(client_id, destination_id), status=status)

    @staticmethod
    def _day_window(profile: ClientDeliveryProfile, now: datetime | None = None) -> tuple[datetime, datetime]:
        zone = ZoneInfo(profile.timezone)
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        local = current.astimezone(zone)
        start_local = datetime(local.year, local.month, local.day, tzinfo=zone)
        end_local = start_local + timedelta(days=1)
        return start_local.astimezone(UTC), end_local.astimezone(UTC)

    def delivered_today(
        self,
        profile: ClientDeliveryProfile,
        *,
        now: datetime | None = None,
    ) -> int:
        """Count links actually placed on this client Sheet during the local day.

        Reconciliation is authoritative for legacy/manual rows. Modern delivered
        batches also contribute their immutable frozen Job Link immediately so
        post-delivery status does not wait for the next Sheet read. We never
        reconstruct an old export URL from mutable current job data.
        """
        destination = ClientSheetDestinationStore(self.repository).get(
            profile.client_id, profile.destination_id, require_ready=False
        )
        start, end = self._day_window(profile, now)
        with self.repository.connect() as connection:
            links = {
                row["normalized_url"]
                for row in connection.execute(
                    "SELECT normalized_url FROM destination_observed_links "
                    "WHERE client_id=? AND destination=? "
                    "AND first_observed_at>=? AND first_observed_at<?",
                    (
                        profile.client_id,
                        destination.logical_uri,
                        start.isoformat(),
                        end.isoformat(),
                    ),
                ).fetchall()
            }

            has_batches = (
                connection.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='daily_batches'"
                ).fetchone()
                is not None
            )
            if has_batches:
                links.update(frozen_delivered_links(
                    connection, client_id=profile.client_id, destination=destination.logical_uri,
                    start=start, end=end,
                ))

        return len(links)

    def reconcile_destination_sheet(
        self,
        profile: ClientDeliveryProfile,
        *,
        gateway,
        require_ready: bool = True,
        expected_batch: tuple[str, str | None] | None = None,
        defer_if_pending: bool = False,
    ) -> dict[str, int]:
        """Observe links; bound profiles must prove scope at read and write."""
        from job_scout.domain.daily_batch import RetryableDestinationConflict
        from job_scout.strict_release_guard import active_binding, link_observation_guard, matches

        binding = active_binding()
        before_import = None
        registration_digest = None
        if binding is not None and matches(binding, profile.client_id, profile.destination_id):
            batch_id, generation_id = expected_batch or (None, None)
            verification = link_observation_guard(
                self.repository, binding, expected_batch_id=batch_id,
                expected_generation_id=generation_id, defer_if_pending=defer_if_pending,
            )
            if verification is None:
                return {"observed_links": 0, "newly_recorded_links": 0}
            before_import, registration_digest = verification
        destination = ClientSheetDestinationStore(self.repository).get(
            profile.client_id,
            profile.destination_id,
            require_ready=require_ready,
        )
        if registration_digest is not None and destination.config_sha256 != registration_digest:
            raise RetryableDestinationConflict("strict_pending_scope_hold")
        metadata = gateway.sheet_metadata(destination.spreadsheet_id)
        matches = [
            item
            for item in metadata
            if item.get("sheet_id") == destination.sheet_id
        ]
        if len(matches) != 1:
            raise BatchConflict("registered Google Sheet tab no longer exists")
        if matches[0].get("title") != destination.tab_name:
            raise BatchConflict(
                "Google Sheet tab was renamed; refresh the destination registration"
            )

        values = gateway.read_table_rows(
            destination.spreadsheet_id, destination.tab_name
        )
        if not values or tuple(values[0]) != destination.header:
            raise BatchConflict(
                "Google Sheets header differs from the registered client schema"
            )
        width = len(destination.header)
        if any(len(row) > width for row in values[1:]):
            raise BatchConflict(
                "Google Sheets rows exceed the registered header width"
            )
        link_header = destination.column_mapping["Job Link"]
        link_index = destination.header.index(link_header)
        links = []
        for row in values[1:]:
            padded = row + [""] * (width - len(row))
            value = str(padded[link_index]).strip()
            if value:
                links.append(value)

        inserted, observed = self.repository.observe_destination_links(
            client_id=profile.client_id,
            destination=destination.logical_uri,
            links=links,
            **({"before_import": before_import} if before_import is not None else {}),
        )
        return {
            "observed_links": observed,
            "newly_recorded_links": inserted,
        }

    def guard_batch_release(
        self,
        profile: ClientDeliveryProfile,
        batch_id: str,
        *,
        gateway,
    ):
        """Reconcile the destination and enforce current profile controls before release."""
        destination = ClientSheetDestinationStore(self.repository).get(
            profile.client_id, profile.destination_id
        )
        from job_scout.export.batch_sheets import ClientSheetPublisher
        from job_scout.storage.daily_batches import DailyBatchStore

        batch_store = DailyBatchStore(self.repository)
        batch = batch_store.get(batch_id)
        if (
            batch.request.client_id != profile.client_id
            or batch.request.destination_id != profile.destination_id
            or batch.request.destination != destination.logical_uri
        ):
            raise BatchConflict("batch does not belong to the selected delivery profile")

        from job_scout.strict_release_guard import active_binding, matches

        binding = active_binding()
        reconciliation = self.reconcile_destination_sheet(
            profile, gateway=gateway,
            **({"expected_batch": (batch.batch_id, batch.generation_id)}
               if binding is not None and matches(binding, profile.client_id, profile.destination_id)
               else {}),
        )
        remaining = self.remaining_today(profile)
        if batch.status == "delivered":
            return batch, reconciliation, remaining

        # If the Sheet append already happened but the response was lost, recovery
        # must commit the existing delivery journal even when reconciliation has
        # reduced the remaining quota to zero. This path performs no new append:
        # finalize will observe the recorded after-digest and only complete the
        # delivery ledger.
        _before, after = batch_store.export_journal(
            batch_id, expected_generation_id=batch.generation_id
        )
        if after is not None:
            publisher = ClientSheetPublisher(batch, gateway, destination)
            if publisher.inspect() == after:
                return batch, reconciliation, remaining

        if profile.delivery_mode == "auto" and batch.request.include_needs_review:
            raise BatchConflict(
                "prepared review-mode batch cannot be auto-released after delivery mode changed"
            )
        if profile.status != "active":
            raise BatchConflict("delivery profile is paused")
        if batch.selected_count > remaining:
            raise BatchConflict(
                "prepared batch exceeds the profile's current remaining daily quota"
            )
        return batch, reconciliation, remaining

    def remaining_today(
        self,
        profile: ClientDeliveryProfile,
        *,
        now: datetime | None = None,
    ) -> int:
        return max(0, profile.daily_quota - self.delivered_today(profile, now=now))
