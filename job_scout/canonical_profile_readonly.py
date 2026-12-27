"""One-profile private read projection; no connection, authority or CLI.

A future protected operation must independently consume a durable reservation,
pin the original database/TLS host/role, and supply the initialized read-only
connection with aggregate egress/deadline enforcement. This helper cannot
authorize or open a connection. It never emits the general operator-state
marker because partial evidence cannot establish a catalogue or controls.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.operator_transport import seal_evidence, transport_key

MARKER = "JOBSIFT_CANONICAL_PROFILE_DISPLAY_CIPHERTEXT="
WORKFLOW = ".github/workflows/client-delivery-control.yml"
CONTEXT = "jobsift-canonical-profile-display-v1"


class DisplayStage(str, Enum):
    """Fixed operation phase only; never exception details or private fields."""

    PIN = "pin"
    CONTEXT = "context"
    EXPIRY = "expiry"
    RECIPIENT = "recipient"
    SCOPE = "scope"
    TARGET = "target"
    AUTHORITY = "authority"
    DRIVER_SETUP = "driver_setup"
    PRECONNECT = "preconnect"
    DRIVER = "driver"
    TRANSACTION = "transaction"
    IDENTITY = "identity"
    SCHEMA = "schema"
    PROFILE = "profile"
    LABELS = "labels"
    RECEIPT = "receipt"
    RECIPIENT_RECEIPT = "recipient_receipt"
    ROLLBACK = "rollback"
    CLOSE = "close"
    OUTCOME = "outcome"
    POST_PIN = "post_pin"


def _ignore_stage(_stage):
    pass


class CanonicalProfileHeld(RuntimeError):
    """Fixed private projection failure, not raw database/provider data."""


def _hold():
    raise CanonicalProfileHeld("canonical profile display held") from None


@dataclass(frozen=True)
class CanonicalProfileScope:
    """Private expected identity supplied by a future trusted launcher."""

    run_id: str
    head_sha: str
    attempt: int
    client_id: str = field(repr=False)
    destination_id: str = field(repr=False)
    spreadsheet_id: str = field(repr=False)
    sheet_id: int
    # Owner-supplied display labels only for a legacy unmanaged profile.
    # Managed labels must come from its exact joined database row.
    client_name: str = field(repr=False)
    destination_name: str = field(repr=False)


def _text(value, limit):
    return type(value) is str and bool(value) and value == value.strip() and len(value) <= limit


def _validate(scope):
    if (
        type(scope) is not CanonicalProfileScope
        or type(scope.attempt) is not int
        or scope.attempt != 1
        or not _text(scope.run_id, 16)
        or not re.fullmatch(r"[1-9][0-9]*", scope.run_id)
        or not _text(scope.head_sha, 40)
        or not re.fullmatch(r"[0-9a-f]{40}", scope.head_sha)
        or not _text(scope.client_id, 160)
        or not _text(scope.destination_id, 160)
        or not _text(scope.spreadsheet_id, 128)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", scope.spreadsheet_id)
        or type(scope.sheet_id) is not int
        or not 0 <= scope.sheet_id <= 2147483647
        or not _text(scope.client_name, 120)
        or not _text(scope.destination_name, 160)
    ):
        _hold()


_SCOPE_SQL = """
SELECT clock_timestamp()::text AS observed_at,
       current_database() AS database_name, current_user AS user_name,
       session_user AS session_name, current_setting('transaction_read_only') AS read_only
"""
# One exact canonical profile. Older deployed schemas predate both additive
# Review columns. Only a truly legacy *unmanaged* row may use that historical
# default. Explicit null/partial/current-preview layouts are never inferred.
# jsonb_exists (not the '?' operator) also preserves the native qmark wrapper's
# exact four bound parameters. No schema probes or extra requests are needed.
_PROFILE_SQL = """
SELECT p.status AS profile_status, p.delivery_mode, p.daily_quota,
       d.status AS sheet_status,
       o.client_id IS NOT NULL AS operator_managed,
       CASE WHEN length(o.display_name) <= 120 THEN o.display_name END AS client_name,
       CASE WHEN length(o.destination_name) <= 160 THEN o.destination_name END AS destination_name
FROM public.client_delivery_profiles p
JOIN public.client_sheet_destinations d ON d.client_id=p.client_id AND d.destination_id=p.destination_id
LEFT JOIN public.operator_clients o ON o.client_id=p.client_id AND o.destination_id=p.destination_id
WHERE p.client_id=? AND p.destination_id=? AND d.spreadsheet_id=? AND d.sheet_id=?
  AND (
    (
      pg_catalog.jsonb_exists(pg_catalog.to_jsonb(d), 'purpose')
      AND pg_catalog.jsonb_exists(pg_catalog.to_jsonb(d), 'preview_of_destination_id')
      AND pg_catalog.to_jsonb(d)->>'purpose'='verified'
      AND pg_catalog.to_jsonb(d)->'preview_of_destination_id'='null'::jsonb
    ) OR (
      NOT pg_catalog.jsonb_exists(pg_catalog.to_jsonb(d), 'purpose')
      AND NOT pg_catalog.jsonb_exists(pg_catalog.to_jsonb(d), 'preview_of_destination_id')
      AND o.client_id IS NULL
    )
  )
LIMIT 2
"""


def read_profile_display(connection, *, scope, raw_key, pin_sha256, initialized_transaction=False,
                         recipient=None, recipient_sha256=None, _stage=_ignore_stage):
    """Return one sealed, deliberately incomplete operator-state-v1 projection.

    Connection is supplied *after* independent durable admission. No factory,
    fallback or credential read exists here; a matching SQL identity alone
    does not establish the TLS target or real authority. The caller must
    discard the result if the protected connection context fails to close.
    """
    _stage(DisplayStage.SCOPE)
    _validate(scope)
    key = transport_key(raw_key) if type(raw_key) is str else None
    if (key is None or getattr(connection, "is_postgres", False) is not True
            or type(pin_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin_sha256)):
        _hold()
    try:
        if recipient is not None or recipient_sha256 is not None:
            _stage(DisplayStage.RECIPIENT)
            from job_scout.canonical_display_pin import validate_recipient

            validate_recipient(recipient, recipient_sha256)
        if initialized_transaction is not True:
            _stage(DisplayStage.TRANSACTION)
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            connection.execute("SET LOCAL lock_timeout = '2s'")
        _stage(DisplayStage.IDENTITY)
        identity = connection.execute(_SCOPE_SQL).fetchone()
        if (
            identity is None
            or identity["database_name"] != "jobsift"
            or identity["user_name"] != "neondb_owner"
            or identity["session_name"] != "neondb_owner"
            or identity["read_only"] != "on"
        ):
            _hold()
        if initialized_transaction is True:
            _stage(DisplayStage.SCHEMA)
            version = connection.execute(
                "SELECT schema_version FROM public.jobsift_schema_metadata WHERE singleton=TRUE"
            ).fetchone()
            if version is None or version["schema_version"] != "postgres-v1":
                _hold()
        _stage(DisplayStage.IDENTITY)
        observed = datetime.fromisoformat(identity["observed_at"])
        if observed.tzinfo is None:
            _hold()
        _stage(DisplayStage.PROFILE)
        rows = connection.execute(
            _PROFILE_SQL,
            (scope.client_id, scope.destination_id, scope.spreadsheet_id, scope.sheet_id),
        ).fetchall()
        if len(rows) != 1:
            _hold()
        _stage(DisplayStage.LABELS)
        row = rows[0]
        managed = row["operator_managed"]
        if (
            type(managed) is not bool
            or (managed and (
                not _text(row["client_name"], 120)
                or not _text(row["destination_name"], 160)
            ))
            or row["profile_status"] not in {"active", "paused"}
            or row["delivery_mode"] not in {"auto", "review"}
            or type(row["daily_quota"]) is not int
            or not 1 <= row["daily_quota"] <= 2000
            or row["sheet_status"] not in {"ready", "disabled"}
        ):
            _hold()
        _stage(DisplayStage.RECEIPT)
        profile_id = delivery_profile_control_id(scope.client_id, scope.destination_id)
        payload = {
            "schema_version": "operator-state-v1",
            "display_only": True, "catalogue_complete": False, "controls_available": False,
            "database": "jobsift", "role": "neondb_owner", "workflow": WORKFLOW,
            "run_id": scope.run_id, "run_attempt": 1, "head_sha": scope.head_sha, "pin_sha256": pin_sha256,
            "observed_at": observed.isoformat(), "truncated": True,
            "profiles": [{
                "profile_id": profile_id,
                # Exact joined managed labels are authoritative; legacy
                # labels are explicitly owner-supplied, never guessed.
                "client_name": row["client_name"] if managed else scope.client_name,
                "destination_name": row["destination_name"] if managed else scope.destination_name,
                "profile_status": row["profile_status"], "delivery_mode": row["delivery_mode"],
                "daily_quota": row["daily_quota"], "sheet_status": row["sheet_status"],
                "operator_managed": managed,
                "delivered_today": None, "pending_batch": None,
            }],
        }
        context = f"{CONTEXT}:{scope.run_id}:{scope.attempt}:{scope.head_sha}:{profile_id}"
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        marker = MARKER + seal_evidence(key, encoded, context=context)
        if recipient is None and recipient_sha256 is None:
            return marker
        _stage(DisplayStage.RECIPIENT_RECEIPT)
        from job_scout.canonical_display_pin import seal_display_pin

        pin = {
            "runId": scope.run_id, "headSha": scope.head_sha, "profileId": profile_id,
            "pinSha256": pin_sha256, "clientName": payload["profiles"][0]["client_name"],
            "destinationName": payload["profiles"][0]["destination_name"],
        }
        sealed_pin = seal_display_pin(
            recipient, recipient_sha256, pin, run_id=scope.run_id, head_sha=scope.head_sha,
            attempt=scope.attempt, profile_id=profile_id, pin_sha256=pin_sha256,
        )
        return marker, sealed_pin
    except Exception:  # noqa: BLE001 - never publish private database/identity details
        _hold()
