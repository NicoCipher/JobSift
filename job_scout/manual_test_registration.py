"""One-shot paused registration transaction for an independently admitted caller.

No CLI, credentials, transport, admission issuer or production route is installed.
The protected caller must independently authenticate the owner's sealed request,
pin its digest and target, and enforce its one-operation resource reservation.
"""
from datetime import UTC, datetime
import json
from uuid import UUID

from job_scout.delivery_destinations import ClientSheetDestinationStore, spreadsheet_id_from_value
from job_scout.delivery_profiles import (
    ClientDeliveryProfile, ClientDeliveryProfileStore, delivery_profile_control_id,
)
from job_scout.domain.daily_batch import BatchConflict
from job_scout.operator_clients import brief_sha256, provisioning_payload_sha256
from job_scout.operator_provisioning import CreateClientPayload, _REQUIRED_MAPPING, _search_brief


def validate_private_registration(private_request, expected_request_sha256):
    if (
        provisioning_payload_sha256(private_request) != expected_request_sha256
        or set(private_request) != {"request_id", "operation", "payload", "sheet_id", "excluded_workbook"}
        or private_request["operation"] != "register_paused_test_client"
    ):
        raise BatchConflict("manual test registration scope is invalid")
    request_id = private_request["request_id"]
    if not isinstance(request_id, str) or str(UUID(request_id)) != request_id or UUID(request_id).version != 4:
        raise BatchConflict("manual test request identity is invalid")
    value = CreateClientPayload.model_validate(private_request["payload"])
    spreadsheet = spreadsheet_id_from_value(value.sheet.url)
    sheet_id = private_request["sheet_id"]
    old = private_request["excluded_workbook"]
    if (
        type(sheet_id) is not int or sheet_id < 0
        or not isinstance(old, str) or spreadsheet_id_from_value(old) != old or old == spreadsheet
        or value.daily_limit != 1 or value.delivery_mode != "review"
        or value.criteria.work_modes != ["remote"] or value.criteria.freshness_hours != 72
        or not set(_REQUIRED_MAPPING) <= value.sheet.column_mapping.keys()
    ):
        raise BatchConflict("manual test registration must be exact, distinct and review-only")
    return request_id, value, spreadsheet, sheet_id


def register_paused_test_client(
    repository, *, private_request: dict[str, object], expected_request_sha256: str, gateway,
) -> dict[str, object]:
    """Use only an already-admitted repository and read-only exact Sheet gateway.

    The pinned digest is NOT authentication/admission. The caller is responsible
    for that external boundary. No automatic retry, activation or Sheet write.
    """
    if getattr(repository, "initialized_only", False) is not True:
        raise BatchConflict("manual test registration scope is invalid")
    request_id, value, spreadsheet, sheet_id = validate_private_registration(
        private_request, expected_request_sha256,
    )
    client_id = f"manual-test-{request_id}"
    destination_id = "jobs"
    plan_id = f"operator-{client_id}"
    brief = _search_brief(client_id, value.criteria)

    class ExactEmptySheet:
        def sheet_metadata(self, file_id):
            if file_id != spreadsheet:
                raise BatchConflict("unexpected test worksheet")
            metadata = gateway.sheet_metadata(file_id)
            matches = [m for m in metadata if m.get("title") == value.sheet.tab]
            if len(matches) != 1 or type(matches[0].get("sheet_id")) is not int or matches[0]["sheet_id"] != sheet_id:
                raise BatchConflict("test worksheet identity changed")
            return matches

        def read_rows(self, file_id, tab):
            if (file_id, tab) != (spreadsheet, value.sheet.tab):
                raise BatchConflict("unexpected test worksheet")
            rows = gateway.read_rows(file_id, tab)
            if not rows or any(any(cell != "" for cell in row) for row in rows[1:]):
                raise BatchConflict("test worksheet is not header-only")
            return rows

    destination = ClientSheetDestinationStore(repository, initialize=False).prepare_google_sheet(
        client_id=client_id, destination_id=destination_id, display_name=f"{value.client_name} Jobs",
        spreadsheet=spreadsheet, tab_name=value.sheet.tab,
        column_mapping=value.sheet.column_mapping, gateway=ExactEmptySheet(),
    )
    now = datetime.now(UTC)
    profile = ClientDeliveryProfile(
        client_id=client_id, destination_id=destination_id, sourcing_plan_id=plan_id,
        daily_quota=1, status="paused", delivery_mode="review", timezone=value.timezone,
        created_at=now, updated_at=now,
    )
    result = {
        "profile_id": delivery_profile_control_id(client_id, destination_id),
        "status": "paused", "delivery_mode": "review", "daily_limit": 1,
    }
    prefix = "gsheet://" + spreadsheet + "/"
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM operator_provisioning_requests WHERE request_id=?", (request_id,)).fetchone():
            raise BatchConflict("manual registration already attempted; reconcile without retry")
        for table in ("operator_clients", "client_delivery_profiles"):
            if connection.execute(
                f"SELECT 1 FROM {table} WHERE client_id=? OR sourcing_plan_id=? LIMIT 1", (client_id, plan_id),
            ).fetchone():
                raise BatchConflict("test client identity already exists")
        if connection.execute(
            "SELECT 1 FROM client_sheet_destinations WHERE client_id=? OR spreadsheet_id=? LIMIT 1",
            (client_id, spreadsheet),
        ).fetchone():
            raise BatchConflict("test workbook is already registered")
        for table in ("group_deliveries", "exports", "destination_observed_links", "daily_batches"):
            if connection.execute(
                f"SELECT 1 FROM {table} WHERE client_id=? OR substr(destination,1,?)=? LIMIT 1",
                (client_id, len(prefix), prefix),
            ).fetchone():
                raise BatchConflict("test workbook or client has prior delivery history")
        # Existing tables and checked stores only: no constructor DDL, upsert
        # collision or legacy history migration is allowed for this new subject.
        ClientSheetDestinationStore.write_prepared(connection, destination)
        connection.execute(
            "INSERT INTO operator_clients (client_id,display_name,destination_id,destination_name,"
            "sourcing_plan_id,search_brief_json,brief_sha256,brief_revision,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (client_id, value.client_name, destination_id, destination.display_name, plan_id,
             brief.model_dump_json(), brief_sha256(brief), 1, now.isoformat(), now.isoformat()),
        )
        ClientDeliveryProfileStore.write_prepared(connection, profile)
        # Existing operation enum represents registration; keep actual intent
        # in the immutable normalized private request digest and paused result.
        connection.execute(
            "INSERT INTO operator_provisioning_requests (request_id,operation,state,request_sha256,"
            "payload_json,result_json,error_code,error_message,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (request_id, "create_client", "completed", expected_request_sha256, "{}",
             json.dumps(result, sort_keys=True, separators=(",", ":")), None, None,
             now.isoformat(), now.isoformat()),
        )
    return result
