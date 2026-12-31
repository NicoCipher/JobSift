"""Authoritative, non-identifying operator state projection.

This module reads durable JobSift state and prints a bounded snapshot that the
operator frontend can consume through public GitHub Actions logs. Review
items and Sheet identifiers are encrypted before output.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.delivery_destinations import (
    ClientSheetDestinationStore,
    logical_destination,
)
from job_scout.delivery_profiles import (
    _DELIVERED_ROWS_SQL,
    _POSTGRES_DELIVERED_ROWS_SQL,
    ClientDeliveryProfile,
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.normalization.core import canonicalize_url
from job_scout.operator_clients import sheet_binding_sha256
from job_scout.operator_transport import seal_evidence, transport_key
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository

MAX_PROFILE_SNAPSHOTS = 100
MAX_BATCH_PREVIEW_ITEMS = 50

_PENDING_PREVIEW_ROWS_SQL = (
    "SELECT ordinal,export_row_json FROM daily_batch_items "
    "WHERE batch_id=? ORDER BY ordinal LIMIT ?"
)
# The private preview consumes only these four canonical frozen export fields.
# Missing keys use the existing empty-string default; preserve the entire row
# if any present preview field is not a JSON string or decoding is unsafe.
# Python's existing coercion/errors still govern these unusual legacy values.
_POSTGRES_PENDING_PREVIEW_ROWS_SQL = """
SELECT i.ordinal, CASE
    WHEN jsonb_typeof(decoded.payload) = 'object'
      AND COALESCE(jsonb_typeof(decoded.payload->'Job Title'), 'string') = 'string'
      AND COALESCE(jsonb_typeof(decoded.payload->'Company Name'), 'string') = 'string'
      AND COALESCE(jsonb_typeof(decoded.payload->'Job Link'), 'string') = 'string'
      AND COALESCE(jsonb_typeof(decoded.payload->'Job Platform'), 'string') = 'string'
    THEN jsonb_build_object(
        'Job Title', COALESCE(decoded.payload->'Job Title', '""'::jsonb),
        'Company Name', COALESCE(decoded.payload->'Company Name', '""'::jsonb),
        'Job Link', COALESCE(decoded.payload->'Job Link', '""'::jsonb),
        'Job Platform', COALESCE(decoded.payload->'Job Platform', '""'::jsonb)
    )::text
    ELSE i.export_row_json
END AS export_row_json
FROM daily_batch_items i
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(i.export_row_json, 'jsonb')
        THEN i.export_row_json::jsonb END AS payload
    OFFSET 0
) decoded
WHERE i.batch_id=? ORDER BY i.ordinal LIMIT ?
"""


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _sheet_ciphertext(
    *,
    profile_id: str,
    spreadsheet_id: str,
    sheet_id: int,
    binding_sha256: str,
    client_name: str,
    destination_name: str,
) -> str | None:
    raw_key = os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip()
    if not raw_key:
        return None
    try:
        padded = raw_key + "=" * (-len(raw_key) % 4)
        key = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        return None
    if len(key) != 32:
        return None

    iv = os.urandom(12)
    url = (
        "https://docs.google.com/spreadsheets/d/"
        f"{spreadsheet_id}/edit#gid={sheet_id}"
    )
    payload = json.dumps(
        {
            "profile_id": profile_id, "sheet_url": url, "binding_sha256": binding_sha256,
            "client_name": client_name, "destination_name": destination_name,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    encrypted = AESGCM(key).encrypt(iv, payload, None)
    ciphertext, tag = encrypted[:-16], encrypted[-16:]
    return ".".join(("v1", _b64url(iv), _b64url(ciphertext), _b64url(tag)))


def _profile_from_row(row) -> ClientDeliveryProfile:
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


def _day_window(
    profile: ClientDeliveryProfile,
    observed_at: datetime,
) -> tuple[datetime, datetime]:
    zone = ZoneInfo(profile.timezone)
    local = observed_at.astimezone(zone)
    start_local = datetime(local.year, local.month, local.day, tzinfo=zone)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


# The cap reader remains unchanged. The operator's existing scoped frozen-row
# query projects one additional scalar: a verified, exact-bound append witness.
# Neither the digests nor the request JSON are transferred to the operator.
_SQLITE_RECEIPT_WITNESS = """CASE WHEN b.purpose='verified'
 AND length(b.export_before_sha256)=64 AND b.export_before_sha256 NOT GLOB '*[^0-9a-f]*'
 AND length(b.export_after_sha256)=64 AND b.export_after_sha256 NOT GLOB '*[^0-9a-f]*'
 AND b.export_before_sha256<>b.export_after_sha256
 AND (CASE WHEN json_valid(b.request_json)
      THEN json_extract(b.request_json,'$.destination_config_sha256') END)=?
 THEN 1 ELSE 0 END AS receipt_bound"""
_POSTGRES_RECEIPT_WITNESS = """CASE WHEN b.purpose='verified'
 AND b.export_before_sha256 ~ '^[0-9a-f]{64}$'
 AND b.export_after_sha256 ~ '^[0-9a-f]{64}$'
 AND b.export_before_sha256<>b.export_after_sha256
 AND (CASE WHEN pg_input_is_valid(b.request_json,'jsonb')
      THEN b.request_json::jsonb->>'destination_config_sha256' END)=?
 THEN 1 ELSE 0 END AS receipt_bound"""


def _receipt_purpose_available(connection) -> bool:
    # The repository translates this bounded schema read to information_schema
    # on PostgreSQL. Older live schemas predate explicit batch purpose.
    return any(row["name"] == "purpose" for row in connection.execute(
        "PRAGMA table_info(daily_batches)"
    ).fetchall())


def _today_delivery_report(
    connection,
    *,
    profile: ClientDeliveryProfile,
    destination: str,
    binding_sha256: str,
    observed_at: datetime,
    purpose_available: bool | None = None,
) -> dict[str, object]:
    if purpose_available is None:
        purpose_available = _receipt_purpose_available(connection)
    start, end = _day_window(profile, observed_at)
    links = {
        row["normalized_url"]
        for row in connection.execute(
            "SELECT normalized_url FROM destination_observed_links "
            "WHERE client_id=? AND destination=? "
            "AND first_observed_at>=? AND first_observed_at<?",
            (profile.client_id, destination, start.isoformat(), end.isoformat()),
        ).fetchall()
    }
    postgres = getattr(connection, "is_postgres", False)
    query = _POSTGRES_DELIVERED_ROWS_SQL if postgres else _DELIVERED_ROWS_SQL
    witness = _POSTGRES_RECEIPT_WITNESS if postgres else _SQLITE_RECEIPT_WITNESS
    params = (profile.client_id, destination, start.isoformat(), end.isoformat())
    if purpose_available:
        params = (binding_sha256, *params)
    else:
        # A legacy schema cannot prove the batch purpose; preserve the
        # existing counted-link union without claiming verified receipts.
        witness = "0 AS receipt_bound"
    query = query.replace("SELECT ", f"SELECT {witness}, ", 1)
    confirmed: set[str] = set()
    unconfirmed: set[str] = set()
    unknown_row = False
    for row in connection.execute(
        query, params,
    ).fetchall():
        export = json.loads(row["export_row_json"])
        raw = export.get("Job Link", "")
        link = str(raw).strip()
        if not link:
            unknown_row = True
            continue
        identity = canonicalize_url(link)
        # Preserve the historical union, including its unusual legacy coercions.
        links.add(identity)
        try:
            parsed = urlsplit(link)
            valid_url = isinstance(raw, str) and parsed.scheme in {"http", "https"} and bool(parsed.hostname)
        except ValueError:
            valid_url = False
        if row["receipt_bound"] == 1 and valid_url:
            confirmed.add(identity)
        else:
            unconfirmed.add(identity)
    return {
        "delivered_today": len(links),
        "receipt_confirmed_links": len(confirmed),
        "receipt_report_complete": purpose_available and not unknown_row and not (unconfirmed - confirmed),
        "delivery_report_window_start": start.isoformat(),
        "delivery_report_window_end": end.isoformat(),
    }


def _pending_batch(connection, *, client_id: str, destination: str, profile_id: str):
    row = connection.execute(
        "SELECT batch_id,status,assembled_at,requested_quota,selected_count,"
        "shortfall,counts_json,export_before_sha256,export_after_sha256 "
        "FROM daily_batches WHERE client_id=? AND destination=? "
        "AND status!='delivered' AND (status='prepared' "
        "OR export_before_sha256 IS NOT NULL OR export_after_sha256 IS NOT NULL) "
        "ORDER BY assembled_at,batch_id LIMIT 1",
        (client_id, destination),
    ).fetchone()
    if row is None:
        return None

    counts = json.loads(row["counts_json"])
    key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
    sealed_preview, preview_count = None, 0
    if key is not None and row["selected_count"] > 0:
        item_rows = connection.execute(
            _POSTGRES_PENDING_PREVIEW_ROWS_SQL
            if getattr(connection, "is_postgres", False) else _PENDING_PREVIEW_ROWS_SQL,
            (row["batch_id"], MAX_BATCH_PREVIEW_ITEMS),
        ).fetchall()
        preview = []
        for item in item_rows:
            export = json.loads(item["export_row_json"])
            link = str(export.get("Job Link", "")).strip()
            preview.append(
                {
                    "ordinal": item["ordinal"],
                    "title": str(export.get("Job Title", "")).strip()[:240],
                    "company": str(export.get("Company Name", "")).strip()[:240],
                    "link": link if len(link) <= 2048 else None,
                    "platform": str(export.get("Job Platform", "")).strip()[:80],
                }
            )
        if preview:
            encoded = json.dumps(preview, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            sealed_preview = seal_evidence(
                key, encoded, context=f"jobsift-operator-preview-v1:{profile_id}:{row['batch_id']}",
            )
            preview_count = len(preview)

    allowed_counts = {
        key: counts.get(key)
        for key in (
            "match_eligible_postings",
            "needs_review_postings",
            "selection_eligible_postings",
            "fresh_eligible_employers",
            "historically_suppressed_groups",
            "previously_delivered_groups",
            "duplicate_postings_collapsed",
            "fresh_eligible_groups",
            "employer_cooldown_suppressed_groups",
            "stale_posting_suppressed_groups",
            "unknown_age_suppressed_groups",
            "invalid_time_suppressed_groups",
            "company_cap_suppressed_groups",
            "selected_groups",
        )
        if isinstance(counts.get(key), int)
    }
    return {
        "batch_id": row["batch_id"],
        "status": row["status"],
        "assembled_at": row["assembled_at"],
        "requested_quota": row["requested_quota"],
        "selected_count": row["selected_count"],
        "shortfall": row["shortfall"],
        "counts": allowed_counts,
        "preview_ciphertext": sealed_preview,
        "preview_truncated": row["selected_count"] > preview_count,
        "recovery_required": (
            row["export_before_sha256"] is not None
            or row["export_after_sha256"] is not None
        ),
    }


def snapshot(repository) -> dict[str, object]:
    # Initializers are intentionally outside the read transaction. SQLite tests
    # may need local schema setup; production Postgres treats these scripts as
    # no-ops and validates its versioned schema in the repository constructor.
    ClientDeliveryProfileStore(repository)
    ClientSheetDestinationStore(repository)
    DailyBatchStore(repository)

    with repository.connect() as connection:
        if getattr(connection, "is_postgres", False):
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
        else:
            connection.execute("BEGIN")

        # The observation clock and the first table read happen in the same
        # statement, which pins the transaction snapshot at the timestamp we
        # publish. This avoids ordering a stale read ahead of a newer mutation.
        if getattr(connection, "is_postgres", False):
            observation = connection.execute(
                "SELECT clock_timestamp()::text AS observed_at,COUNT(*) AS profile_count "
                "FROM client_delivery_profiles"
            ).fetchone()
        else:
            observation = connection.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%f+00:00','now') AS observed_at,"
                "COUNT(*) AS profile_count FROM client_delivery_profiles"
            ).fetchone()
        if observation is None:
            raise RuntimeError("operator state observation boundary is unavailable")
        observed_at = datetime.fromisoformat(str(observation["observed_at"]))
        purpose_available = _receipt_purpose_available(connection)
        profile_rows = connection.execute(
            "SELECT * FROM client_delivery_profiles "
            "ORDER BY client_id,destination_id LIMIT ?",
            (MAX_PROFILE_SNAPSHOTS + 1,),
        ).fetchall()
        truncated = len(profile_rows) > MAX_PROFILE_SNAPSHOTS

        if getattr(connection, "is_postgres", False):
            operator_table = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema='public' AND table_name='operator_clients') AS present"
            ).fetchone()
            has_operator_clients = bool(operator_table and operator_table["present"])
        else:
            operator_table = connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='operator_clients'"
            ).fetchone()
            has_operator_clients = operator_table is not None

        rows: list[dict[str, object]] = []
        for profile_row in profile_rows[:MAX_PROFILE_SNAPSHOTS]:
            profile = _profile_from_row(profile_row)
            destination_row = connection.execute(
                "SELECT status,spreadsheet_id,sheet_id,config_sha256,updated_at FROM client_sheet_destinations "
                "WHERE client_id=? AND destination_id=?",
                (profile.client_id, profile.destination_id),
            ).fetchone()
            if destination_row is None:
                raise RuntimeError("delivery profile destination is missing")

            destination = logical_destination(profile.destination_id)
            profile_id = delivery_profile_control_id(profile.client_id, profile.destination_id)
            operator_row = (
                connection.execute(
                    "SELECT display_name,destination_name FROM operator_clients "
                    "WHERE client_id=? AND destination_id=?",
                    (profile.client_id, profile.destination_id),
                ).fetchone()
                if has_operator_clients
                else None
            )
            rows.append(
                {
                    "profile_id": profile_id,
                    "profile_status": profile.status,
                    "delivery_mode": profile.delivery_mode,
                    "daily_quota": profile.daily_quota,
                    "timezone": profile.timezone,
                    "sheet_status": destination_row["status"],
                    "operator_managed": operator_row is not None,
                    "private_labels": operator_row is not None,
                    # GitHub workflow logs may be public. Both managed names
                    # travel only in the existing owner-private AEAD envelope.
                    "client_name": None,
                    "destination_name": None,
                    "sheet_ciphertext": (
                        _sheet_ciphertext(
                            profile_id=profile_id,
                            spreadsheet_id=destination_row["spreadsheet_id"],
                            sheet_id=destination_row["sheet_id"],
                            client_name=operator_row["display_name"],
                            destination_name=operator_row["destination_name"],
                            binding_sha256=sheet_binding_sha256(
                                profile_id, destination_row["config_sha256"],
                                destination_row["updated_at"], destination_row["status"],
                            ),
                        )
                        if operator_row is not None
                        else None
                    ),
                    **_today_delivery_report(
                        connection,
                        profile=profile,
                        destination=destination,
                        binding_sha256=destination_row["config_sha256"],
                        observed_at=observed_at,
                        purpose_available=purpose_available,
                    ),
                    "pending_batch": _pending_batch(
                        connection,
                        client_id=profile.client_id,
                        destination=destination,
                        profile_id=profile_id,
                    ),
                }
            )

    return {
        "schema_version": "operator-state-v1",
        "observed_at": observed_at.isoformat(),
        "control_request_id": (
            os.getenv("JOBSIFT_CONTROL_REQUEST_ID", "").strip() or None
        ),
        "profiles": rows,
        "truncated": truncated,
    }


def main() -> None:
    database_path = Path(os.getenv("JOBSIFT_DATABASE", "/tmp/jobsift.sqlite3"))
    try:
        repository = create_repository(database_path)
        payload = json.dumps(snapshot(repository), sort_keys=True, separators=(",", ":"))
    except Exception:  # noqa: BLE001 - do not echo private backend errors to a public log
        raise SystemExit("JobSift could not read and protect operator state.") from None
    print("JOBSIFT_OPERATOR_STATE=" + payload)


if __name__ == "__main__":
    main()
