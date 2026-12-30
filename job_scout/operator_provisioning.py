"""Process one frontend operator provisioning request inside trusted runtime."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS_V2,
    ClientSheetDestination,
    ClientSheetDestinationStore,
    spreadsheet_id_from_value,
)
from job_scout.delivery_profiles import (
    ClientDeliveryProfile,
    ClientDeliveryProfileStore,
    PendingReviewBatchConflict,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import BatchConflict
from job_scout.domain.models import SearchBrief
from job_scout.export.batch_sheets import GoogleSheetsGateway, sheet_destination
from job_scout.normalization.country_codes import country_name
from job_scout.operator_clients import (
    OperatorProvisioningStore,
    brief_sha256,
    provisioning_payload_sha256,
    sheet_binding_sha256,
)
from job_scout.storage.factory import create_repository
from job_scout.storage.postgres_connect import connect_postgres
from job_scout.storage.sqlite import SQLiteRepository


class ProvisioningFailure(ValueError):
    """Safe operator-facing provisioning failure with no private payload values."""

    def __init__(self, message: str, *, code: str = "PROVISIONING_ERROR") -> None:
        super().__init__(message)
        self.code = code


def _safe_failure(error: Exception) -> tuple[str, str]:
    if isinstance(error, ProvisioningFailure):
        return error.code, str(error)
    if isinstance(error, ValidationError):
        return "VALIDATION_ERROR", "Some client setup fields are invalid."
    if isinstance(error, PendingReviewBatchConflict):
        return "PENDING_REVIEW_BATCH", str(error)
    if isinstance(error, BatchConflict):
        return (
            "SHEET_OR_STATE_ERROR",
            "JobSift could not verify the Sheet setup or client state. Check the Sheet and try again.",
        )
    if isinstance(error, ValueError):
        return "VALIDATION_ERROR", "Client setup could not be validated."
    return (
        "PROVISIONING_ERROR",
        "JobSift could not verify the Google Sheet or save the client.",
    )


def _encrypt_result(value: dict[str, object]) -> str:
    raw_key = os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip()
    if not raw_key:
        raise ProvisioningFailure("Secure onboarding result transport is unavailable.")
    try:
        padded = raw_key + "=" * (-len(raw_key) % 4)
        key = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise ProvisioningFailure(
            "Secure onboarding result transport is unavailable."
        ) from exc
    if len(key) != 32:
        raise ProvisioningFailure("Secure onboarding result transport is unavailable.")
    iv = os.urandom(12)
    plaintext = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    encrypted = AESGCM(key).encrypt(iv, plaintext, None)
    ciphertext, tag = encrypted[:-16], encrypted[-16:]

    def b64url(part: bytes) -> str:
        return base64.urlsafe_b64encode(part).rstrip(b"=").decode()

    return ".".join(("v1", b64url(iv), b64url(ciphertext), b64url(tag)))


_REQUIRED_MAPPING = ("Job Title", "Company Name", "Job Link")
_HEADER_ALIASES = {
    "Job Title": ("job title", "title", "role", "position"),
    "Company Name": ("company name", "company", "employer"),
    "Job Link": ("job link", "link", "url", "application link", "apply link"),
    "Job Platform": ("job platform", "platform", "source"),
    "Job Description": ("job description", "description", "summary"),
}


class CriteriaPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role_titles: list[str]
    country: str | None = None
    countries: list[str] | None = Field(default=None, min_length=1, max_length=64)
    work_modes: list[str]
    exclusions: list[str] = Field(default_factory=list)
    preferred_terms: list[str] = Field(default_factory=list)
    freshness_hours: int = Field(default=72, ge=1, le=72)

    @field_validator("role_titles", "work_modes")
    @classmethod
    def nonempty_list(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("at least one value is required")
        return cleaned

    @model_validator(mode="after")
    def explicit_countries(self) -> CriteriaPayload:
        fields = {"country", "countries"} & self.model_fields_set
        values = self.countries if "countries" in fields else [self.country]
        if len(fields) != 1 or not values or any(
            value is None or not re.fullmatch(r"[A-Za-z]{2}", value.strip())
            or country_name(value) is None
            for value in values
        ):
            raise ValueError("provide one or more valid two-letter country codes")
        return self

    def country_names(self) -> list[str]:
        values = self.countries if self.countries is not None else [self.country or ""]
        return sorted({resolved for value in values if (resolved := country_name(value))})

    @field_validator("work_modes")
    @classmethod
    def valid_modes(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip().casefold() for item in value if item.strip()]
        if any(item not in {"remote", "hybrid", "onsite"} for item in cleaned):
            raise ValueError("work mode must be remote, hybrid, or onsite")
        return cleaned


class SheetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    tab: str
    column_mapping: dict[str, str] = Field(default_factory=dict)

    @field_validator("url", "tab")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Sheet URL and tab are required")
        return value


class CreateClientPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_name: str
    criteria: CriteriaPayload
    daily_limit: int = Field(ge=1, le=2000)
    delivery_mode: str
    timezone: str
    sheet: SheetPayload

    @field_validator("client_name")
    @classmethod
    def client_name_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("client name is required")
        return value[:120]

    @field_validator("delivery_mode")
    @classmethod
    def valid_delivery_mode(cls, value: str) -> str:
        value = value.strip().casefold()
        if value not in {"review", "auto"}:
            raise ValueError("delivery mode must be review or auto")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("client timezone is required")
        ZoneInfo(value)
        return value


class InspectSheetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sheet_url: str
    tab: str

    @field_validator("sheet_url", "tab")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Sheet URL and tab are required")
        return value


class UpdateSheetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    expected_binding_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sheet: SheetPayload

    @model_validator(mode="after")
    def explicit_mapping(self):
        if (not set(_REQUIRED_MAPPING) <= set(self.sheet.column_mapping)
                or len(self.sheet.column_mapping) > 20
                or len(self.sheet.url) > 2048 or len(self.sheet.tab) > 120
                or any(not key.strip() or not value.strip() or len(key) > 80 or len(value) > 200
                       for key, value in self.sheet.column_mapping.items())):
            raise ValueError("explicit required Sheet mapping is missing")
        return self


def _managed_sheet_binding(connection, profile_id):
    candidates = [row for row in connection.execute(
        "SELECT client_id,destination_id,sourcing_plan_id FROM client_delivery_profiles"
    ) if delivery_profile_control_id(row["client_id"], row["destination_id"]) == profile_id]
    if len(candidates) != 1:
        raise BatchConflict("operator profile was not found uniquely")
    profile = candidates[0]
    scope = (profile["client_id"], profile["destination_id"])
    client = connection.execute(
        "SELECT sourcing_plan_id FROM operator_clients WHERE client_id=? AND destination_id=?", scope
    ).fetchone()
    row = connection.execute(
        "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?", scope
    ).fetchone()
    if (client is None or row is None or client["sourcing_plan_id"] != profile["sourcing_plan_id"]):
        raise BatchConflict("operator-managed Sheet profile is not registered")
    destination = ClientSheetDestinationStore._from_row(row)
    if destination.purpose != "verified" or destination.status != "ready":
        raise BatchConflict("operator-managed verified Sheet is not ready")
    binding = sheet_binding_sha256(profile_id, row["config_sha256"], row["updated_at"], row["status"])
    return destination, binding


def _require_update_sheet_claim(connection, request):
    row = connection.execute(
        "SELECT state,operation,request_sha256,updated_at FROM operator_provisioning_requests WHERE request_id=?",
        (request.request_id,),
    ).fetchone()
    if (row is None or row["state"] != "running" or row["operation"] != "update_sheet"
            or row["request_sha256"] != request.request_sha256
            or row["updated_at"] != request.updated_at.isoformat()):
        raise ProvisioningFailure(
            "The Sheet request changed. Check its status before retrying.", code="REQUEST_STATE_CHANGED"
        )


def _update_operator_sheet(repository, *, request, value: UpdateSheetPayload, gateway):
    lease = request.updated_at.isoformat()
    with repository.connect() as connection:
        _require_update_sheet_claim(connection, request)
        prior, binding = _managed_sheet_binding(connection, value.profile_id)
    if binding != value.expected_binding_sha256:
        raise ProvisioningFailure("The Sheet registration changed. Refresh it before saving.", code="SHEET_BINDING_CHANGED")
    prepared = ClientSheetDestinationStore(repository).prepare_google_sheet(
        client_id=prior.client_id, destination_id=prior.destination_id,
        display_name=prior.display_name, spreadsheet=value.sheet.url,
        tab_name=value.sheet.tab, column_mapping=value.sheet.column_mapping, gateway=gateway,
    )
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_update_sheet_claim(connection, request)
        current, binding = _managed_sheet_binding(connection, value.profile_id)
        if binding != value.expected_binding_sha256:
            raise ProvisioningFailure("The Sheet registration changed. Refresh it before saving.", code="SHEET_BINDING_CHANGED")
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(client_sheet_destinations)")}
        if (prepared.spreadsheet_id != current.spreadsheet_id and {"purpose", "preview_of_destination_id"} <= columns
                and connection.execute(
                    "SELECT 1 FROM client_sheet_destinations WHERE client_id=? AND purpose='needs_review' "
                    "AND preview_of_destination_id=? LIMIT 1", (current.client_id, current.destination_id),
                ).fetchone() is not None):
            raise ProvisioningFailure("The associated Review tab must be resolved before changing workbooks.", code="REVIEW_DESTINATION_BOUND")
        changed = prepared.config_sha256 != current.config_sha256
        if changed:
            # Existing shared writer lock and unresolved-append guard; no separate publisher.
            ClientSheetDestinationStore.write_prepared(connection, prepared)
            binding = sheet_binding_sha256(value.profile_id, prepared.config_sha256,
                                           prepared.updated_at.isoformat(), prepared.status)
        result = {"profile_id": value.profile_id, "sheet_status": "ready",
                  "binding_sha256": binding, "changed": changed}
        completed = connection.execute(
            "UPDATE operator_provisioning_requests SET state='completed',payload_json='{}',result_json=?,"
            "error_code=NULL,error_message=NULL,updated_at=? WHERE request_id=? AND state='running' AND updated_at=?",
            (json.dumps(result, sort_keys=True, separators=(",", ":")), datetime.now(UTC).isoformat(),
             request.request_id, lease),
        )
        if completed.rowcount != 1:
            raise ProvisioningFailure("The Sheet request changed. Check its status before retrying.", code="REQUEST_STATE_CHANGED")
    return result


def _read_payload(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("invalid provisioning payload") from exc
    if not isinstance(value, dict):
        raise TypeError("provisioning payload must be an object")
    return value


def _slug(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return normalized[:48] or "client"


def _client_id(name: str, request_id: str) -> str:
    suffix = hashlib.sha256(f"{request_id}:{name}".encode()).hexdigest()[:10]
    return f"{_slug(name)}-{suffix}"


def _search_brief(client_id: str, criteria: CriteriaPayload) -> SearchBrief:
    return SearchBrief.model_validate(
        {
            "client_id": client_id,
            "target_roles": criteria.role_titles,
            "target_market": {
                "countries": criteria.country_names(),
                "intent": "must",
                "unknown_policy": "review",
            },
            "work_mode": {
                "modes": criteria.work_modes,
                "intent": "must",
                "unknown_policy": "review",
            },
            "avoid_terms": criteria.exclusions,
            "preferred_terms": criteria.preferred_terms,
            "posting_freshness": {
                "max_age_hours": criteria.freshness_hours,
                "unknown_policy": "reject",
            },
        }
    )


def _normalized_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def propose_mapping(header: list[str]) -> dict[str, str]:
    normalized = {_normalized_header(value): value for value in header if value.strip()}
    mapping: dict[str, str] = {}
    for field, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            target = normalized.get(alias)
            if target is not None:
                mapping[field] = target
                break
    return mapping


def inspect_sheet(
    *,
    sheet_url: str,
    tab: str,
    gateway,
) -> dict[str, object]:
    spreadsheet_id = spreadsheet_id_from_value(sheet_url)
    metadata = gateway.sheet_metadata(spreadsheet_id)
    tabs = [
        str(item.get("title", "")).strip()
        for item in metadata
        if str(item.get("title", "")).strip()
    ]
    if tab not in tabs:
        raise BatchConflict("Google Sheets tab was not found uniquely")
    rows = gateway.read_rows(spreadsheet_id, tab)
    if not rows:
        raise BatchConflict("Google Sheets tab has no header row")
    header = [str(value) for value in rows[0]]
    mapping = propose_mapping(header)
    missing = [field for field in _REQUIRED_MAPPING if field not in mapping]
    return {
        "tabs": tabs,
        "selected_tab": tab,
        "headers": header,
        "proposed_mapping": mapping,
        "missing_required_fields": missing,
    }



def health_check(
    database_url: str,
    gateway,
    *,
    database_connect=None,
    request_factory=None,
) -> dict[str, object]:
    """Verify Neon and Google authentication without writing to the database."""
    try:
        if not database_url.strip():
            raise ValueError("database URL is missing")
        with connect_postgres(
            "operator_health", database_url,
            legacy_connect=database_connect,
            connect_timeout=8,
            options="-c default_transaction_read_only=on",
        ) as connection:
            row = connection.execute("SELECT 1").fetchone()
            if row is None or int(row[0]) != 1:
                raise RuntimeError("database health query returned an unexpected result")
    except Exception as exc:
        raise ProvisioningFailure(
            "The JobSift database connection could not be verified.",
            code="DATABASE_UNAVAILABLE",
        ) from exc

    credentials = getattr(getattr(gateway, "session", None), "credentials", None)
    if credentials is None:
        raise ProvisioningFailure(
            "Google Sheets runtime credentials are unavailable.",
            code="GOOGLE_AUTH_UNAVAILABLE",
        )
    try:
        if request_factory is None:
            from google.auth.transport.requests import Request

            request = Request()
        else:
            request = request_factory()
        credentials.refresh(request)
    except Exception as exc:
        raise ProvisioningFailure(
            "Google Sheets authentication could not be verified.",
            code="GOOGLE_AUTH_FAILED",
        ) from exc

    return {
        "database_status": "connected",
        "google_auth_status": "authenticated",
        "checked_at": datetime.now(UTC).isoformat(),
    }

class PausedClientRegistration(BaseModel):
    """Exact prepared-sheet witness from an independently admitted caller."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    operation: Literal["create_client"]
    profile_status: Literal["paused"]
    sheet_id: int = Field(strict=True, ge=0)
    header_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload: CreateClientPayload

    @field_validator("request_id")
    @classmethod
    def canonical_request_id(cls, value: str) -> str:
        parsed = UUID(value)
        if str(parsed) != value or parsed.version != 4:
            raise ValueError("canonical registration request identity required")
        return value


def register_prepared_paused_client(
    repository,
    *,
    private_request: dict[str, object],
    expected_request_sha256: str,
    prepared: ClientSheetDestination,
) -> dict[str, object]:
    """Commit a new paused/review client using the existing registration writer.

    The caller must independently authenticate the owner, verify the exact
    selected worksheet/header (including existing rows/identity), and hold the
    real operation-scoped resource admission before invoking this core. An
    expected request digest alone is not authority. No transport, DDL, hosted
    route, workflow or activation is installed here.
    """
    if (getattr(repository, "initialized_only", False) is not True
            or provisioning_payload_sha256(private_request) != expected_request_sha256):
        raise BatchConflict("paused registration request scope is invalid")
    value = PausedClientRegistration.model_validate(private_request)
    payload = value.payload
    client_id = _client_id(payload.client_name, value.request_id)
    plan_id = f"operator-{client_id}"
    # Revalidate even a copied Pydantic object; copy(update=...) can bypass
    # its immutable header/config fingerprint and purpose validators.
    destination = ClientSheetDestination.model_validate(prepared.model_dump())
    # A V2 physical header cannot be registered using a nine-column mapping
    # (or a partial/aliased date column) and silently enter the V1 publisher.
    has_delivered_on = any(
        re.sub(r"[^a-z0-9]+", " ", header.casefold()).strip() == "delivered on"
        for header in destination.header
    )
    if has_delivered_on and (
        destination.header != DELIVERY_FIELDS_V2
        or destination.column_mapping != {field: field for field in DELIVERY_FIELDS_V2}
    ):
        raise BatchConflict("prepared worksheet layout does not match paused registration request")
    if (
        payload.delivery_mode != "review"
        or not set(_REQUIRED_MAPPING) <= payload.sheet.column_mapping.keys()
        or destination.purpose != "verified"
        or destination.status != "ready"
        or destination.client_id != client_id
        or destination.destination_id != "jobs"
        or destination.display_name != f"{payload.client_name} Jobs"
        or destination.spreadsheet_id != spreadsheet_id_from_value(payload.sheet.url)
        or destination.sheet_id != value.sheet_id
        or destination.tab_name != payload.sheet.tab
        or destination.header_sha256 != value.header_sha256
        or destination.column_mapping != payload.sheet.column_mapping
    ):
        raise BatchConflict("prepared worksheet does not match paused registration request")
    return _write_operator_registration(
        repository,
        request_id=value.request_id,
        client_id=client_id,
        client_name=payload.client_name,
        destination=destination,
        sourcing_plan_id=plan_id,
        brief=_search_brief(client_id, payload.criteria),
        daily_limit=payload.daily_limit,
        delivery_mode=payload.delivery_mode,
        timezone=payload.timezone,
        paused_request_sha256=expected_request_sha256,
    )


def _reject_new_registration_conflicts(connection, *, client_id, destination, sourcing_plan_id):
    """New-only identity and legacy receipt checks under the common writer lock."""
    for table in ("operator_clients", "client_delivery_profiles"):
        if connection.execute(
            f"SELECT 1 FROM {table} WHERE client_id=? OR sourcing_plan_id=? LIMIT 1",
            (client_id, sourcing_plan_id),
        ).fetchone():
            raise BatchConflict("registration client or sourcing identity already exists")
    if connection.execute(
        "SELECT 1 FROM client_sheet_destinations WHERE client_id=? OR "
        "(spreadsheet_id=? AND (sheet_id=? OR tab_name=?)) LIMIT 1",
        (client_id, destination.spreadsheet_id, destination.sheet_id, destination.tab_name),
    ).fetchone():
        raise BatchConflict("registration client or physical worksheet already exists")
    # A legacy gsheet URI has only a title, not the numeric worksheet ID.
    # An old title in this workbook can be the same physical sheet renamed.
    # Without independent historical numeric identity, hold that ambiguity.
    legacy = sheet_destination(destination.spreadsheet_id, destination.tab_name)
    legacy_prefix = legacy[:legacy.rindex("/") + 1]
    for table in ("group_deliveries", "exports", "destination_observed_links", "daily_batches"):
        if connection.execute(
            f"SELECT 1 FROM {table} WHERE client_id=? OR substr(destination,1,?)=? LIMIT 1",
            (client_id, len(legacy_prefix), legacy_prefix),
        ).fetchone():
            raise BatchConflict("registration client or worksheet has prior history")
    for table in ("historical_imports", "historical_job_links"):
        if connection.execute(
            f"SELECT 1 FROM {table} WHERE client_id=? LIMIT 1", (client_id,),
        ).fetchone():
            raise BatchConflict("registration client has prior imported history")


def _write_operator_registration(
    repository,
    *,
    request_id: str,
    client_id: str,
    client_name: str,
    destination,
    sourcing_plan_id: str,
    brief: SearchBrief,
    daily_limit: int,
    delivery_mode: str,
    timezone: str,
    paused_request_sha256: str | None = None,
) -> dict[str, object]:
    now = datetime.now(UTC)
    digest = brief_sha256(brief)
    new_paused = paused_request_sha256 is not None
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        request_row = connection.execute(
            "SELECT state FROM operator_provisioning_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if new_paused:
            if request_row is not None:
                raise BatchConflict("registration request already exists; reconcile without retry")
            _reject_new_registration_conflicts(
                connection, client_id=client_id, destination=destination,
                sourcing_plan_id=sourcing_plan_id,
            )
        elif request_row is None or request_row["state"] != "running":
            raise ValueError("provisioning request is not running")

        ClientSheetDestinationStore.write_prepared(connection, destination)

        destination_row = connection.execute(
            "SELECT status,spreadsheet_id,sheet_id FROM client_sheet_destinations "
            "WHERE client_id=? AND destination_id=?",
            (client_id, destination.destination_id),
        ).fetchone()
        if destination_row is None or destination_row["status"] != "ready":
            raise BatchConflict("verified client Sheet destination is not ready")

        existing_client = connection.execute(
            "SELECT created_at,brief_revision FROM operator_clients WHERE client_id=?",
            (client_id,),
        ).fetchone()
        client_created_at = (
            existing_client["created_at"]
            if existing_client is not None
            else now.isoformat()
        )
        brief_revision = (
            int(existing_client["brief_revision"]) + 1
            if existing_client is not None
            else 1
        )
        new_client_sql = (
            "INSERT INTO operator_clients "
            "(client_id,display_name,destination_id,destination_name,sourcing_plan_id,"
            "search_brief_json,brief_sha256,brief_revision,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)"
        )
        update_client_sql = (
            " ON CONFLICT(client_id) DO UPDATE SET "
            "display_name=excluded.display_name,"
            "destination_id=excluded.destination_id,"
            "destination_name=excluded.destination_name,"
            "sourcing_plan_id=excluded.sourcing_plan_id,"
            "search_brief_json=excluded.search_brief_json,"
            "brief_sha256=excluded.brief_sha256,"
            "brief_revision=excluded.brief_revision,"
            "updated_at=excluded.updated_at"
        )
        connection.execute(
            new_client_sql if new_paused else new_client_sql + update_client_sql,
            (
                client_id,
                client_name,
                destination.destination_id,
                destination.display_name,
                sourcing_plan_id,
                brief.model_dump_json(),
                digest,
                brief_revision,
                client_created_at,
                now.isoformat(),
            ),
        )

        existing_profile = connection.execute(
            "SELECT created_at FROM client_delivery_profiles "
            "WHERE client_id=? AND destination_id=?",
            (client_id, destination.destination_id),
        ).fetchone()
        profile_created_at = (
            datetime.fromisoformat(existing_profile["created_at"])
            if existing_profile is not None
            else now
        )
        profile = ClientDeliveryProfile(
            client_id=client_id,
            destination_id=destination.destination_id,
            sourcing_plan_id=sourcing_plan_id,
            daily_quota=daily_limit,
            status="paused" if new_paused else "active",
            delivery_mode=delivery_mode,
            timezone=timezone,
            created_at=profile_created_at,
            updated_at=now,
        )
        ClientDeliveryProfileStore.write_prepared(connection, profile)

        result = {
            "client_name": client_name,
            "destination_name": destination.display_name,
            "profile_id": delivery_profile_control_id(
                profile.client_id,
                profile.destination_id,
            ),
            "delivery_mode": profile.delivery_mode,
            "daily_limit": profile.daily_quota,
            "sheet_status": destination.status,
            "brief_revision": brief_revision,
        }
        if new_paused:
            result["profile_status"] = "paused"
            # No prior queued/running row or plaintext request. Receipt and
            # all three registration records commit or roll back together.
            connection.execute(
                "INSERT INTO operator_provisioning_requests "
                "(request_id,operation,state,request_sha256,payload_json,result_json,"
                "error_code,error_message,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (request_id, "create_client", "completed", paused_request_sha256, "{}",
                 json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                 None, None, now.isoformat(), now.isoformat()),
            )
        else:
            completed = connection.execute(
                "UPDATE operator_provisioning_requests "
                "SET state='completed',payload_json='{}',result_json=?,"
                "error_code=NULL,error_message=NULL,"
                "updated_at=? WHERE request_id=? AND state='running'",
                (
                    json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    now.isoformat(),
                    request_id,
                ),
            )
            if completed.rowcount != 1:
                raise ValueError("provisioning request state changed before activation")
    return result


def _require_sheet_update_enabled():
    if (os.getenv("JOBSIFT_OPERATOR_SHEET_UPDATE_ENABLED") != "true"
            or os.getenv("JOBSIFT_NEON_TRANSFER_GUARD") != "true"):
        raise ProvisioningFailure("Sheet updates are not enabled.", code="SHEET_UPDATE_HELD")


def _validated_update_envelope(value, request_id, control_request_id):
    try:
        if (type(value) is not dict or set(value) != {"operation", "request_id", "control_request_id", "payload"}
                or value["operation"] != "update_sheet" or value["request_id"] != request_id
                or value["control_request_id"] != control_request_id
                or str(UUID(request_id)) != request_id or UUID(request_id).version != 4
                or str(UUID(control_request_id)) != control_request_id or UUID(control_request_id).version != 4):
            raise ValueError("wrong envelope")
        return UpdateSheetPayload.model_validate(value["payload"]).model_dump(mode="json")
    except (ValueError, TypeError, AttributeError):
        raise ProvisioningFailure("The encrypted Sheet request did not match its reference.", code="REQUEST_ENVELOPE_MISMATCH") from None


def process_request(
    repository,
    *,
    request_id: str,
    operation: str,
    payload: dict[str, object],
    gateway,
) -> dict[str, object]:
    if operation == "update_sheet":
        _require_sheet_update_enabled()
        # The reviewed worker path is disposable local SQLite only; no hosted
        # admission or raw Postgres fallback is installed.
        if type(repository) is not SQLiteRepository or repository.remote_url:
            raise ProvisioningFailure("Sheet update transfer admission is held.", code="SHEET_UPDATE_ADMISSION_HELD")
    requests = OperatorProvisioningStore(repository)
    existing = requests.get(request_id)
    payload_sha = provisioning_payload_sha256(payload)
    if existing is None:
        requests.create(request_id=request_id, operation=operation, payload=payload)
    elif existing.operation != operation:
        # A stable request ID belongs to one operation, not just to a payload.
        # Never claim/relabel a prior result, or run a different operation
        # under an existing queued or failed request.
        raise ProvisioningFailure(
            "This request belongs to a different operation. Start a new request.",
            code="REQUEST_OPERATION_CONFLICT",
        )
    elif existing.request_sha256 != payload_sha:
        raise ValueError("provisioning request payload changed")
    current = requests.claim(request_id)
    if current.state == "completed":
        return current.result or {}

    try:
        if operation == "inspect_sheet":
            value = InspectSheetPayload.model_validate(payload)
            result = inspect_sheet(
                sheet_url=value.sheet_url,
                tab=value.tab,
                gateway=gateway,
            )
        elif operation == "create_client":
            value = CreateClientPayload.model_validate(payload)
            # Ensure the pre-existing delivery-profile schema exists before the
            # atomic activation transaction writes the profile row directly.
            ClientDeliveryProfileStore(repository)
            client_id = _client_id(value.client_name, request_id)
            destination_id = "jobs"
            destination_name = f"{value.client_name} Jobs"
            sourcing_plan_id = f"operator-{client_id}"
            brief = _search_brief(client_id, value.criteria)

            inspection = inspect_sheet(
                sheet_url=value.sheet.url,
                tab=value.sheet.tab,
                gateway=gateway,
            )
            mapping = value.sheet.column_mapping or inspection["proposed_mapping"]
            if not isinstance(mapping, dict):
                raise ValueError("Sheet column mapping is invalid")
            missing = [field for field in _REQUIRED_MAPPING if field not in mapping]
            if missing:
                raise ValueError(
                    "Sheet mapping is missing required fields: " + ", ".join(missing)
                )

            destination = ClientSheetDestinationStore(repository).prepare_google_sheet(
                client_id=client_id,
                destination_id=destination_id,
                display_name=destination_name,
                spreadsheet=value.sheet.url,
                tab_name=value.sheet.tab,
                column_mapping={str(k): str(v) for k, v in mapping.items()},
                gateway=gateway,
            )
            result = _write_operator_registration(
                repository,
                request_id=request_id,
                client_id=client_id,
                client_name=value.client_name,
                destination=destination,
                sourcing_plan_id=sourcing_plan_id,
                brief=brief,
                daily_limit=value.daily_limit,
                delivery_mode=value.delivery_mode,
                timezone=value.timezone,
            )
        elif operation == "update_sheet":
            result = _update_operator_sheet(repository, request=current,
                                            value=UpdateSheetPayload.model_validate(payload), gateway=gateway)
        else:
            raise ValueError("provisioning operation is not implemented yet")
    except Exception as exc:
        code, message = _safe_failure(exc)
        if operation == "update_sheet":
            # A stale worker must not fail the successor's lease or completed receipt.
            with repository.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE operator_provisioning_requests SET state='failed',payload_json='{}',"
                    "error_code=?,error_message=?,updated_at=? WHERE request_id=? AND state='running' "
                    "AND operation='update_sheet' AND request_sha256=? AND updated_at=?",
                    (code[:80], message[:1000], datetime.now(UTC).isoformat(), request_id,
                     current.request_sha256, current.updated_at.isoformat()),
                )
        else:
            requests.fail(request_id, code=code, message=message)
        raise ProvisioningFailure(message, code=code) from exc

    if operation not in {"create_client", "update_sheet"}:
        requests.complete(request_id, result)
    return result


def main() -> None:
    request_id = os.getenv("JOBSIFT_PROVISION_REQUEST_ID", "").strip().casefold()
    operation = os.getenv("JOBSIFT_PROVISION_OPERATION", "").strip()
    payload_file = os.getenv("JOBSIFT_PROVISION_PAYLOAD_FILE", "").strip()
    control_request_id = os.getenv("JOBSIFT_CONTROL_REQUEST_ID", "").strip()
    if not request_id or not operation or not payload_file:
        raise SystemExit("provisioning request ID, operation and payload are required")
    parsed = UUID(request_id)
    if str(parsed) != request_id:
        raise SystemExit("provisioning request ID must be canonical")

    try:
        if operation == "update_sheet":
            _require_sheet_update_enabled()
            # Hosted durable transfer admission is not installed. Stop before
            # opening the encrypted request's plaintext payload or constructing
            # database/Google gateways, even if both flags are enabled.
            raise ProvisioningFailure("Sheet update transfer admission is held.", code="SHEET_UPDATE_ADMISSION_HELD")
        if operation in {"health_check", "inspect_sheet", "create_client"}:
            # These hosted operations can read Neon or write provisioning state.
            # No genuine transfer reservation/connector exists yet. Hold before
            # reading the payload, constructing Google credentials or a repository.
            raise ProvisioningFailure(
                "Hosted client provisioning and backend health admission is held.",
                code="PROVISIONING_ADMISSION_HELD",
            )
        payload = _read_payload(Path(payload_file))
        # The update envelope cannot be replayed under a legacy outer action.
        if payload.get("operation") == "update_sheet":
            raise ProvisioningFailure("The encrypted Sheet request did not match its reference.", code="REQUEST_ENVELOPE_MISMATCH")
        if operation == "health_check":
            if payload:
                raise ProvisioningFailure(
                    "Backend health checks do not accept a payload.",
                    code="VALIDATION_ERROR",
                )
            try:
                gateway = GoogleSheetsGateway()
            except Exception as exc:
                raise ProvisioningFailure(
                    "Google Sheets runtime credentials are unavailable.",
                    code="GOOGLE_AUTH_UNAVAILABLE",
                ) from exc
            result = health_check(
                os.getenv("NEON_DATABASE_URL", ""),
                gateway,
            )
        elif operation in {"inspect_sheet", "create_client"}:
            repository = create_repository(
                Path(os.getenv("JOBSIFT_DATABASE", "/tmp/jobsift-provision.sqlite3"))
            )
            result = process_request(
                repository,
                request_id=request_id,
                operation=operation,
                payload=payload,
                gateway=GoogleSheetsGateway(),
            )
        else:
            raise ProvisioningFailure(
                "The requested backend operation is not supported.",
                code="VALIDATION_ERROR",
            )
    except ProvisioningFailure as exc:
        print(
            "JOBSIFT_PROVISION_ERROR="
            + json.dumps(
                {
                    "request_id": request_id,
                    "control_request_id": control_request_id,
                    "operation": operation,
                    "code": exc.code,
                    "message": str(exc)[:500],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        raise SystemExit(1) from exc
    except Exception as exc:
        print(
            "JOBSIFT_PROVISION_ERROR="
            + json.dumps(
                {
                    "request_id": request_id,
                    "control_request_id": control_request_id,
                    "operation": operation,
                    "code": "PROVISIONING_UNEXPECTED",
                    "message": (
                        "JobSift could not verify the Google Sheet or complete the operation."
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        raise SystemExit(1) from exc

    print(
        "JOBSIFT_PROVISION_RESULT_CIPHERTEXT="
        + _encrypt_result(
            {
                "request_id": request_id,
                "control_request_id": control_request_id,
                "operation": operation,
                "result": result,
            }
        )
    )


if __name__ == "__main__":
    main()
