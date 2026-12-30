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
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from job_scout.delivery_destinations import (
    ClientSheetDestinationStore,
    logical_destination,
    paired_legacy_destination,
    require_no_unresolved_legacy_append,
)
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
                           start: datetime, end: datetime,
                           legacy_destination: str | None = None) -> set[str]:
    """Read frozen canonical link identities without transferring unused descriptions."""
    sql = (_POSTGRES_DELIVERED_ROWS_SQL
           if getattr(connection, "is_postgres", False) else _DELIVERED_ROWS_SQL)
    destinations = (destination,)
    if legacy_destination is not None:
        # Both placeholders are bound values. Preserve the ordinary one-scope SQL.
        sql = sql.replace("b.destination=?", "b.destination IN (?,?)")
        destinations += (legacy_destination,)
    links = set()
    for row in connection.execute(
        sql, (client_id, *destinations, start.isoformat(), end.isoformat()),
    ).fetchall():
        export = json.loads(row["export_row_json"])
        link = str(export.get("Job Link", "")).strip()
        if link:
            links.add(canonicalize_url(link))
    return links


def confirmed_legacy_candidates(connection, *, client_id: str, legacy_destination: str,
                                candidates: set[str], before: datetime | None = None) -> set[str]:
    """Bounded, exact frozen link membership; no mutable current-job lookup.

    SQL narrows to candidate URL bases; only the original frozen link,
    canonicalized in Python, is evidence. Invalid JSON that cannot be safely
    inspected holds rather than silently re-dating an unknown receipt.
    """
    if not candidates:
        return set()
    pg = getattr(connection, "is_postgres", False)
    valid = ("pg_input_is_valid(i.export_row_json, 'jsonb')" if pg
             else "json_valid(i.export_row_json)")
    link_sql = ("i.export_row_json::jsonb->>'Job Link'" if pg
                else "json_extract(i.export_row_json,'$.Job Link')")
    base = (
        " FROM daily_batch_items i JOIN daily_batches b ON b.batch_id=i.batch_id "
        "WHERE b.client_id=? AND b.destination=? AND b.status='delivered' "
        "AND b.delivered_at IS NOT NULL"
    )
    params = (client_id, legacy_destination)
    if before is not None:
        base += " AND b.delivered_at<?"
        params += (before.isoformat(),)
    if connection.execute("SELECT 1" + base + " AND NOT " + valid + " LIMIT 1", params).fetchone():
        raise BatchConflict("legacy frozen receipt cannot be safely inspected")
    expression = f"CASE WHEN {valid} THEN {link_sql} END"
    found = set()
    ordered = sorted(candidates)
    for start in range(0, len(ordered), 100):
        chunk = ordered[start:start + 100]
        bases = []
        for candidate in chunk:
            parts = urlsplit(candidate)
            bases.append(urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")).lower())
        values = ",".join("(?)" for _ in bases)
        # Compare URL bases before decoding the candidate suffix. The final
        # Python canonicalization still distinguishes case-sensitive paths and
        # all nontracking query values. No broad prefix/LIKE match.
        raw = "lower(trim(frozen_link))"
        if pg:
            base_url = f"rtrim(split_part(split_part({raw},chr(63),1),chr(35),1),'/')"
        else:
            before_query = f"substr({raw},1,instr({raw}||char(63),char(63))-1)"
            base_url = f"rtrim(substr({before_query},1,instr({before_query}||char(35),char(35))-1),'/')"
        rows = connection.execute(
            "WITH candidate_base(url_base) AS (VALUES " + values + "), "
            "frozen AS (SELECT " + expression + " AS frozen_link" + base + ") "
            "SELECT frozen_link FROM frozen WHERE EXISTS (SELECT 1 FROM candidate_base c "
            "WHERE " + base_url + "=c.url_base)",
            (*bases, *params),
        ).fetchall()
        for row in rows:
            raw = row["frozen_link"]
            if isinstance(raw, str):
                identity = canonicalize_url(raw)
                if identity in candidates:
                    found.add(identity)
    return found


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

    def update_equivalent_file_plan(
        self, profile: ClientDeliveryProfile, *, new_plan_id: str,
    ) -> ClientDeliveryProfile:
        """Change just the file-backed plan under the shared writer lock.

        The operator verifies the path and equivalent policy before calling this.
        No pending logical or physical Sheet append may cross a policy change.
        """
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select(connection, profile.client_id, profile.destination_id)
            if row is None or self._from_row(row) != profile:
                raise BatchConflict("delivery profile changed; retry from current status")
            managed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_clients'"
            ).fetchone()
            if managed and connection.execute(
                "SELECT 1 FROM operator_clients WHERE client_id=?", (profile.client_id,),
            ).fetchone():
                raise BatchConflict("managed criteria must use the existing criteria control")
            dest_row = connection.execute(
                "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?",
                (profile.client_id, profile.destination_id),
            ).fetchone()
            if dest_row is None:
                raise BatchConflict("registered delivery destination required")
            destination = ClientSheetDestinationStore._from_row(dest_row)
            if destination.purpose != "verified" or destination.status != "ready":
                raise BatchConflict("verified ready delivery destination required")
            legacy = f"gsheet://{destination.spreadsheet_id}/" + quote(destination.tab_name, safe="")
            if connection.execute(
                "SELECT 1 FROM daily_batches WHERE client_id=? AND destination IN (?,?) "
                "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
                "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
                "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
                (profile.client_id, destination.logical_uri, legacy),
            ).fetchone():
                raise BatchConflict("resolve the pending delivery batch before changing the plan")
            require_no_unresolved_legacy_append(connection, profile.client_id, legacy)
            if new_plan_id == profile.sourcing_plan_id:
                return profile
            value = profile.model_copy(update={
                "sourcing_plan_id": new_plan_id, "updated_at": datetime.now(UTC)
            })
            result = connection.execute(
                "UPDATE client_delivery_profiles SET sourcing_plan_id=?,updated_at=? "
                "WHERE client_id=? AND destination_id=? AND sourcing_plan_id=? AND updated_at=?",
                (value.sourcing_plan_id, value.updated_at.isoformat(), profile.client_id,
                 profile.destination_id, profile.sourcing_plan_id, profile.updated_at.isoformat()),
            )
            if result.rowcount != 1:
                raise BatchConflict("delivery profile changed; retry from current status")
            actual = self._select(connection, profile.client_id, profile.destination_id)
            if actual is None or self._from_row(actual) != value:
                raise BatchConflict("plan change could not be verified")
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
        # Preserve the original day snapshot before opening the connection.
        current = now or datetime.now(UTC)
        with self.repository.connect() as connection:
            return self.delivered_today_under_lock(connection, profile, destination, now=current)

    @staticmethod
    def delivered_today_under_lock(connection, profile, destination, *, now=None):
        """Same existing quota accounting, inside a caller's writer transaction."""
        start, end = ClientDeliveryProfileStore._day_window(profile, now)
        alias = paired_legacy_destination(profile.client_id, destination)
        observed_sql = (
            "SELECT normalized_url FROM destination_observed_links "
            "WHERE client_id=? AND destination=? "
            "AND first_observed_at>=? AND first_observed_at<?"
        )
        table_exists_sql = (
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_batches'"
        )
        dates = (start.isoformat(), end.isoformat())
        observed_params = (profile.client_id, destination.logical_uri, *dates)
        if alias is not None:
            # A prior-day observation of the same canonical link must not
            # become today's usage merely because it was re-observed after
            # registration. The bounded current-day rows anti-join exact
            # earlier membership, not a full history payload.
            observed_sql = (
                "SELECT d.normalized_url FROM destination_observed_links d "
                "WHERE d.client_id=? AND d.destination IN (?,?) "
                "AND d.first_observed_at>=? AND d.first_observed_at<? "
                "AND NOT EXISTS (SELECT 1 FROM destination_observed_links p "
                "WHERE p.client_id=d.client_id AND p.destination IN (?,?) "
                "AND p.normalized_url=d.normalized_url AND p.first_observed_at<?)"
            )
            observed_params = (profile.client_id, destination.logical_uri, alias, *dates,
                               destination.logical_uri, alias, dates[0])
            has_batches = connection.execute(table_exists_sql).fetchone() is not None
            if has_batches:
                require_no_unresolved_legacy_append(connection, profile.client_id, alias)
        links = {
            row["normalized_url"]
            for row in connection.execute(observed_sql, observed_params).fetchall()
        }
        if alias is not None:
            links = {canonicalize_url(value) for value in links}
            if has_batches:
                links.difference_update(confirmed_legacy_candidates(
                    connection, client_id=profile.client_id, legacy_destination=alias,
                    candidates=links, before=start,
                ))
        else:
            has_batches = connection.execute(table_exists_sql).fetchone() is not None
        if has_batches:
            links.update(frozen_delivered_links(
                connection, client_id=profile.client_id, destination=destination.logical_uri,
                start=start, end=end, legacy_destination=alias,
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

        alias = paired_legacy_destination(profile.client_id, destination)
        inserted, observed = self.repository.observe_destination_links(
            client_id=profile.client_id,
            destination=destination.logical_uri,
            links=links,
            **({"legacy_registration": destination} if alias is not None else {}),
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
