"""Recoverable Google Sheets publication for an explicitly configured batch destination."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC
from typing import Protocol
from urllib.parse import quote, unquote, urlparse
from zoneinfo import ZoneInfo

from job_scout.delivery_destinations import DELIVERED_ON, DELIVERY_FIELDS_V2, ClientSheetDestination
from job_scout.domain.daily_batch import (
    BatchConflict,
    DailyBatchResult,
    RetryableDestinationConflict,
)
from job_scout.domain.review_preview import REVIEW_PURPOSE, ReviewPreviewResult, same_review_link
from job_scout.export.csv_exporter import CSV_COLUMNS
from job_scout.storage.daily_batches import digest

SHEET_COLUMNS = [*CSV_COLUMNS, "Status", "Batch ID", "Batch Prepared At", "Job ID"]
MAX_DATE_PROJECTION_ROWS = 2000
MAX_DATE_PROJECTION_RESPONSE = 512 * 1024
_DATE_MARKER = re.compile(r"Pending:[0-9a-f]{64}")



def sheet_destination(spreadsheet_id: str, tab: str) -> str:
    if not spreadsheet_id or not all(c.isalnum() or c in "-_" for c in spreadsheet_id):
        raise BatchConflict("invalid spreadsheet ID")
    if not tab or any(c in tab for c in "\r\n!"):
        raise BatchConflict("invalid sheet tab")
    return f"gsheet://{spreadsheet_id}/{quote(tab, safe='')}"


def parse_sheet_destination(value: str) -> tuple[str, str]:
    parsed = urlparse(value)
    if (
        parsed.scheme != "gsheet"
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise BatchConflict("invalid Google Sheets destination")
    tab = unquote(parsed.path[1:])
    if value != sheet_destination(parsed.netloc, tab):
        raise BatchConflict("Google Sheets destination is not canonical")
    return parsed.netloc, tab


class SheetsGateway(Protocol):
    def read_rows(self, spreadsheet_id: str, tab: str) -> list[list[str]]: ...

    def append_rows(self, spreadsheet_id: str, tab: str, rows: list[list[str]]) -> None: ...

    def read_table_rows(self, spreadsheet_id: str, tab: str) -> list[list[str]]: ...

    def append_table_rows(
        self, spreadsheet_id: str, tab: str, rows: list[list[str]]
    ) -> None: ...

    def sheet_metadata(self, spreadsheet_id: str) -> list[dict[str, object]]: ...

    def replace_delivery_dates(self, spreadsheet_id: str, sheet_id: int, column_index: int,
                               markers: tuple[str, ...], date: str) -> bool: ...


class GoogleSheetsGateway:
    """Application Default Credentials; share the sheet with the runtime identity."""

    _registration: ClientSheetDestination | None = None

    def __init__(self, *, registration: ClientSheetDestination | None = None,
                 authorize_write: Callable[[], None] | None = None, approved_link: str | None = None):
        self._approved_link = approved_link
        self._registration = registration
        self._authorize_write = authorize_write
        self._append_attempted = False
        try:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
        except ImportError as error:
            raise OSError("install job-scout[sheets] for Google Sheets delivery") from error
        try:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/spreadsheets"]
            )
            self.session = (AuthorizedSession(credentials, max_refresh_attempts=0)
                            if registration is not None else AuthorizedSession(credentials))
        except Exception as error:
            raise OSError("Google Sheets runtime credentials are unavailable") from error

    @staticmethod
    def _range_url(spreadsheet_id: str, a1: str) -> str:
        return (
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
            f"/values/{quote(a1, safe='')}"
        )

    @classmethod
    def _url(cls, spreadsheet_id: str, tab: str) -> str:
        # Legacy fixed contract.
        a1 = "'" + tab.replace("'", "''") + "'!A:I"
        return cls._range_url(spreadsheet_id, a1)

    @classmethod
    def _table_url(cls, spreadsheet_id: str, tab: str) -> str:
        # A sheet-only A1 range lets Google return/append the used table width.
        a1 = "'" + tab.replace("'", "''") + "'"
        return cls._range_url(spreadsheet_id, a1)

    def read_rows(self, spreadsheet_id: str, tab: str) -> list[list[str]]:
        try:
            response = self.session.get(self._url(spreadsheet_id, tab), timeout=30)
            response.raise_for_status()
            return response.json().get("values", [])
        except Exception as error:
            raise OSError("Google Sheets read failed") from error

    def append_rows(self, spreadsheet_id: str, tab: str, rows: list[list[str]]) -> None:
        if not rows:
            return
        try:
            response = self.session.post(
                self._url(spreadsheet_id, tab) + ":append",
                params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                json={"majorDimension": "ROWS", "values": rows},
                timeout=60,
            )
            response.raise_for_status()
        except Exception as error:
            raise OSError("Google Sheets append outcome uncertain; retry this batch") from error

    def _registered_id(self, spreadsheet_id, tab):
        registered = self._registration
        if (registered is None or spreadsheet_id != registered.spreadsheet_id
                or tab != registered.tab_name or registered.status != "ready"
                or registered.purpose != "verified"):
            raise RetryableDestinationConflict("Sheet registration changed")
        return registered.sheet_id

    def read_table_rows(self, spreadsheet_id: str, tab: str) -> list[list[str]]:
        try:
            if self._registration is not None:
                # Resolve the quoted tab and verify its numeric identity in
                # the same read as the cells. Never fall back to a title-only
                # values response if the tab has been replaced.
                sheet_id = self._registered_id(spreadsheet_id, tab)
                response = self.session.get(
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}",
                    params={
                        "ranges": "'" + tab.replace("'", "''") + "'",
                        "fields": "spreadsheetId,sheets(properties(sheetId,title),"
                                  "data(startRow,startColumn,rowData(values(formattedValue))))",
                    },
                    timeout=30, allow_redirects=False,
                )
                response.raise_for_status()
                body = response.json()
                sheet, = body["sheets"]
                grid, = sheet["data"]
                properties = sheet["properties"]
                if (response.status_code != 200 or body["spreadsheetId"] != spreadsheet_id
                        or type(properties["sheetId"]) is not int or properties["sheetId"] != sheet_id
                        or properties["title"] != tab or grid.get("startRow", 0) != 0
                        or grid.get("startColumn", 0) != 0):
                    raise ValueError("unconfirmed Sheet read")
                rows = [[cell.get("formattedValue", "") for cell in row.get("values", [])]
                        for row in grid["rowData"]]
                if not all(type(cell) is str for row in rows for cell in row):
                    raise ValueError("unconfirmed Sheet values")
                return rows
            response = self.session.get(self._table_url(spreadsheet_id, tab), timeout=30)
            response.raise_for_status()
            return response.json().get("values", [])
        except Exception as error:
            raise OSError("Google Sheets read failed") from error

    def append_table_rows(
        self, spreadsheet_id: str, tab: str, rows: list[list[str]]
    ) -> None:
        if not rows:
            return
        if self._registration is not None:
            sheet_id = self._registered_id(spreadsheet_id, tab)
            if (self._append_attempted or len(rows) != 1 or not callable(self._authorize_write)
                    or len(rows[0]) != len(self._registration.header)
                    or not all(isinstance(cell, str) for cell in rows[0])):
                raise RetryableDestinationConflict("registered append held")
            cells = [{"userEnteredValue": {"stringValue": cell}} for cell in rows[0]]
            self._authorize_write()
            self._append_attempted = True
            try:
                response = self.session.post(
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
                    json={"requests": [{"appendCells": {"sheetId": sheet_id,
                          "rows": [{"values": cells}], "fields": "userEnteredValue"}}]},
                    timeout=60, allow_redirects=False,
                )
                if response.status_code != 200:
                    raise OSError("unconfirmed response")
            except Exception:  # noqa: BLE001 - any network failure is uncertain
                raise OSError("registered append outcome uncertain; reconcile") from None
            return
        try:
            response = self.session.post(
                self._table_url(spreadsheet_id, tab) + ":append",
                params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                json={"majorDimension": "ROWS", "values": rows},
                timeout=60,
            )
            response.raise_for_status()
        except Exception as error:
            raise OSError("Google Sheets append outcome uncertain; retry this batch") from error

    def replace_delivery_dates(self, spreadsheet_id: str, sheet_id: int, column_index: int,
                               markers: tuple[str, ...], date: str) -> bool:
        """One bounded, literal cosmetic update; no retry, auth refresh or full read."""
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,127}", spreadsheet_id)
                or type(sheet_id) is not int or sheet_id < 0
                or type(column_index) is not int or column_index != len(DELIVERY_FIELDS_V2) - 1
                or type(markers) is not tuple or not 1 <= len(markers) <= MAX_DATE_PROJECTION_ROWS
                or any(type(value) is not str or _DATE_MARKER.fullmatch(value) is None for value in markers)
                or len(set(markers)) != len(markers)
                or type(date) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date) is None):
            return False
        # Reuse the token already established by the authoritative append/read.
        # No AuthorizedSession reauthentication/retry on this optional operation.
        try:
            import requests

            credentials = self.session.credentials
            token = credentials.token
            if not credentials.valid or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
                return False
            grid = {"sheetId": sheet_id, "startRowIndex": 1,
                    "startColumnIndex": column_index, "endColumnIndex": column_index + 1}
            body = {"requests": [{"findReplace": {
                "find": marker, "replacement": date, "matchCase": True, "matchEntireCell": True,
                "searchByRegex": False, "includeFormulas": False, "range": grid,
            }} for marker in markers]}
            if self._registration is not None:
                if (not self._append_attempted or len(markers) != 1
                        or self._registered_id(spreadsheet_id, self._registration.tab_name) != sheet_id):
                    return False
                self._authorize_write()
            with requests.Session() as session:
                session.trust_env = False
                with session.post(
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
                    json=body, headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"},
                    timeout=(5, 5), allow_redirects=False, stream=True,
                ) as response:
                    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                        return False
                    data = bytearray()
                    for chunk in response.iter_content(chunk_size=4096):
                        if len(data) + len(chunk) > MAX_DATE_PROJECTION_RESPONSE:
                            return False
                        data.extend(chunk)
            result = json.loads(data)
            if not isinstance(result, dict) or result.get("spreadsheetId") != spreadsheet_id:
                return False
            replies = result.get("replies")
            if not isinstance(replies, list) or len(replies) != len(markers):
                return False
            for reply in replies:
                if type(reply) is not dict or set(reply) != {"findReplace"}:
                    return False
                count = reply["findReplace"]
                if type(count) is not dict or any(
                    type(count.get(key)) is not int or count[key] != 1
                    for key in ("valuesChanged", "rowsChanged", "occurrencesChanged", "sheetsChanged")
                ) or type(count.get("formulasChanged", 0)) is not int or count.get("formulasChanged", 0) != 0:
                    return False
            return True
        except Exception:  # noqa: BLE001 - cosmetic only; never reappend or expose provider errors
            return False

    def ensure_client_sheet(self, spreadsheet_id: str, tab: str, headers: list[str]) -> None:
        """Create the requested worksheet and seed headers only when it is empty."""
        metadata = self.sheet_metadata(spreadsheet_id)
        matches = [item for item in metadata if item.get("title") == tab]
        if len(matches) > 1:
            raise OSError("Google Sheets contains duplicate worksheet titles")
        if not matches:
            try:
                response = self.session.post(
                    f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
                    json={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
                    timeout=30,
                )
                response.raise_for_status()
            except Exception as error:
                raise OSError("Google Sheets worksheet creation failed") from error
        # Read the entire used range: the legacy A:I reader can miss cells farther right.
        existing = self.read_table_rows(spreadsheet_id, tab)
        if existing:
            return
        a1 = "'" + tab.replace("'", "''") + "'!A1"
        try:
            response = self.session.put(
                self._range_url(spreadsheet_id, a1),
                params={"valueInputOption": "RAW"},
                json={"majorDimension": "ROWS", "values": [headers]},
                timeout=30,
            )
            response.raise_for_status()
        except Exception as error:
            raise OSError("Google Sheets header initialization failed") from error

    def sheet_metadata(self, spreadsheet_id: str) -> list[dict[str, object]]:
        if self._registration is not None and spreadsheet_id != self._registration.spreadsheet_id:
            raise RetryableDestinationConflict("Sheet registration changed")
        try:
            response = self.session.get(
                f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}",
                params={"fields": "sheets(properties(sheetId,title))"},
                timeout=30, **({"allow_redirects": False} if self._registration is not None else {}),
            )
            response.raise_for_status()
            return [
                {
                    "sheet_id": item.get("properties", {}).get("sheetId"),
                    "title": item.get("properties", {}).get("title"),
                }
                for item in response.json().get("sheets", [])
            ]
        except Exception as error:
            raise OSError("Google Sheets metadata read failed") from error


class BatchSheetPublisher:
    def __init__(self, result: DailyBatchResult, gateway: SheetsGateway):
        self.result = result
        self.gateway = gateway
        self.spreadsheet_id, self.tab = parse_sheet_destination(result.request.destination)

    def _read(self) -> list[list[str]]:
        values = self.gateway.read_rows(self.spreadsheet_id, self.tab)
        if not values or values[0] != SHEET_COLUMNS:
            raise RetryableDestinationConflict("Google Sheets header differs from the delivery contract")
        if any(len(row) > len(SHEET_COLUMNS) for row in values[1:]):
            raise RetryableDestinationConflict("Google Sheets rows exceed the delivery contract")
        if any(not any(row) for row in values[1:]):
            raise RetryableDestinationConflict("Google Sheets contains an internal blank row; remove it before release")
        return [row + [""] * (len(SHEET_COLUMNS) - len(row)) for row in values]

    @staticmethod
    def _digest(values: list[list[str]]) -> str:
        # Operator Status can change without invalidating publication recovery.
        return digest([[cell for i, cell in enumerate(row) if i != 5] for row in values])

    def _rows(self, frozen: list[dict[str, str]]) -> list[list[str]]:
        if len(frozen) != len(self.result.items):
            raise BatchConflict("frozen rows do not match prepared batch items")
        prepared = self.result.assembled_at.astimezone(UTC).isoformat()
        return [
            [
                *(row[column] for column in CSV_COLUMNS),
                "",
                self.result.batch_id,
                prepared,
                item.representative_job_id,
            ]
            for row, item in zip(frozen, self.result.items)
        ]

    def plan(self, frozen: list[dict[str, str]]) -> tuple[str, str]:
        values = self._read()
        if any(row[6] == self.result.batch_id for row in values[1:]):
            raise RetryableDestinationConflict("batch marker already exists without a delivery journal")
        additions = self._rows(frozen)
        return self._digest(values), self._digest(values + additions)

    def inspect(self) -> str:
        return self._digest(self._read())

    def publish(
        self, frozen: list[dict[str, str]], before: str, after: str, *,
        before_append: Callable[[], None] | None = None,
    ) -> None:
        current = self.inspect()
        if current == after:
            return
        if current != before:
            raise RetryableDestinationConflict("Google Sheets changed; reconcile before retry")
        rows = self._rows(frozen)
        if before_append is not None:
            before_append()
        self.gateway.append_rows(self.spreadsheet_id, self.tab, rows)
        if self.inspect() != after:
            raise RetryableDestinationConflict("Google Sheets append could not be verified; reconcile")

class ClientSheetPublisher:
    """Publish a frozen batch into a client-owned, explicitly mapped Sheet."""

    def __init__(
        self,
        result: DailyBatchResult | ReviewPreviewResult,
        gateway: SheetsGateway,
        destination: ClientSheetDestination,
    ):
        self.result = result
        self.gateway = gateway
        self.destination = destination
        self.preview = isinstance(result, ReviewPreviewResult)
        if destination.purpose != (REVIEW_PURPOSE if self.preview else "verified"):
            raise BatchConflict("batch and registered destination purposes differ")
        if self.preview and destination.preview_of_destination_id != result.request.verified_destination_id:
            raise BatchConflict("Review preview belongs to a different verified destination")
        if result.request.client_id != destination.client_id:
            raise BatchConflict("batch client does not own this delivery destination")
        if result.request.destination_id != destination.destination_id:
            raise BatchConflict("batch destination identity does not match registration")
        if result.request.destination_config_sha256 != destination.config_sha256:
            raise BatchConflict("client delivery destination changed after batch preparation")
        self.header = list(destination.header)
        self.project_date = not self.preview and DELIVERED_ON in destination.column_mapping
        self.target_index = {name: self.header.index(name) for name in destination.column_mapping.values()}
        self.owned = {
            self.header.index(target)
            for source, target in destination.column_mapping.items()
            if source not in {"Status", DELIVERED_ON}
        }

    def _read(self) -> list[list[str]]:
        metadata = self.gateway.sheet_metadata(self.destination.spreadsheet_id)
        current = [
            item
            for item in metadata
            if item.get("sheet_id") == self.destination.sheet_id
        ]
        if len(current) != 1:
            raise RetryableDestinationConflict("registered Google Sheet tab no longer exists")
        if current[0].get("title") != self.destination.tab_name:
            raise RetryableDestinationConflict(
                "Google Sheet tab was renamed; refresh the destination registration"
            )

        values = self.gateway.read_table_rows(
            self.destination.spreadsheet_id, self.destination.tab_name
        )
        if not values or tuple(values[0]) != self.destination.header:
            raise RetryableDestinationConflict(
                "Google Sheets header differs from the registered client schema"
            )
        width = len(self.header)
        if any(len(row) > width for row in values[1:]):
            raise RetryableDestinationConflict(
                "Google Sheets rows exceed the registered header width"
            )
        if any(not any(row) for row in values[1:-1]):
            raise RetryableDestinationConflict(
                "Google Sheets contains an internal blank row; reconcile before release"
            )
        return [row + [""] * (width - len(row)) for row in values]

    def _digest(self, values: list[list[str]]) -> str:
        # Unmapped client-owned cells and mapped Status are intentionally mutable.
        body = [
            [row[index] for index in sorted(self.owned)]
            for row in values[1:]
        ]
        return digest(
            {
                "header_sha256": self.destination.header_sha256,
                "row_count": max(0, len(values) - 1),
                "owned_values": body,
                **({"purpose": REVIEW_PURPOSE} if self.preview else {}),
            }
        )

    def _date_markers(self) -> tuple[str, ...]:
        if not self.project_date or not self.result.generation_id:
            return ()
        return tuple("Pending:" + digest([
            self.destination.config_sha256, self.result.batch_id, self.result.generation_id,
            item.ordinal, item.representative_job_id,
        ]) for item in self.result.items)

    def project_confirmed_dates(self, committed: DailyBatchResult) -> bool:
        # Caller invokes only after the existing store's context has committed.
        # This optional projection does not enter the export journal/digest.
        if (not self.project_date or committed.status != "delivered" or committed.delivered_at is None
                or committed.delivered_at.utcoffset() is None or committed.batch_id != self.result.batch_id
                or committed.generation_id != self.result.generation_id or committed.request != self.result.request
                or committed.items != self.result.items):
            return False
        markers = self._date_markers()
        if not 1 <= len(markers) <= MAX_DATE_PROJECTION_ROWS:
            return False
        try:
            # Frozen physical destination from the confirmed publication,
            # not a later rebinding. No extra database or sheet read required.
            return self.gateway.replace_delivery_dates(
                self.destination.spreadsheet_id, self.destination.sheet_id,
                self.header.index(DELIVERED_ON), markers,
                committed.delivered_at.astimezone(ZoneInfo("Africa/Lagos")).date().isoformat(),
            ) is True
        except Exception:  # noqa: BLE001 - best effort display cannot affect delivery receipt
            return False

    def _rows(self, frozen: list[dict[str, str]]) -> list[list[str]]:
        if len(frozen) != len(self.result.items):
            raise BatchConflict("frozen rows do not match prepared batch items")
        if self.preview:
            expected = [self.result.request.row.export()]
            if frozen != expected:
                raise BatchConflict("Review preview public receipt changed")
            output = [""] * len(self.header)
            for source, target in self.destination.column_mapping.items():
                output[self.header.index(target)] = expected[0][source]
            return [output]
        prepared = self.result.assembled_at.astimezone(UTC).isoformat()
        rows = []
        markers = self._date_markers()
        for row, item in zip(frozen, self.result.items):
            source_values = {
                **row,
                "Status": "",
                "Batch ID": self.result.batch_id,
                "Batch Prepared At": prepared,
                "Job ID": item.representative_job_id,
                **({DELIVERED_ON: markers[item.ordinal - 1] if markers else ""} if self.project_date else {}),
            }
            output = [""] * len(self.header)
            for source, target in self.destination.column_mapping.items():
                output[self.header.index(target)] = source_values[source]
            rows.append(output)
        return rows

    def plan(self, frozen: list[dict[str, str]]) -> tuple[str, str]:
        values = self._read()
        if self.preview:
            link_index = self.target_index[self.destination.column_mapping["Job Link"]]
            if any(same_review_link(self.result.request.row.canonical_url, row[link_index])
                   for row in values[1:]):
                raise RetryableDestinationConflict("Review preview link already visible without a journal")
        batch_target = self.destination.column_mapping.get("Batch ID")
        if batch_target is not None:
            index = self.header.index(batch_target)
            if any(row[index] == self.result.batch_id for row in values[1:]):
                raise RetryableDestinationConflict(
                    "batch marker already exists without a delivery journal"
                )
        additions = self._rows(frozen)
        if isinstance(self.gateway, GoogleSheetsGateway) and self.gateway._registration is not None:
            # Reconciliation may precede planning. Catch an exact link or
            # its application alias added in the interval, before journaling.
            from job_scout.delivery_delta import _identity, _url

            col = self.target_index[self.destination.column_mapping["Job Link"]]
            if len(additions) != 1 or additions[0][col] != self.gateway._approved_link:
                raise RetryableDestinationConflict("registered application link changed")
            candidate = _identity(_url(additions[0][col]))
            if any(row[col].strip() and _identity(_url(row[col])) == candidate for row in values[1:]):
                raise RetryableDestinationConflict("registered link already visible")
        return self._digest(values), self._digest(values + additions)

    def inspect(self) -> str:
        return self._digest(self._read())

    def publish(
        self, frozen: list[dict[str, str]], before: str, after: str, *,
        before_append: Callable[[], None] | None = None,
    ) -> None:
        current = self.inspect()
        if current == after:
            return
        if current != before:
            raise RetryableDestinationConflict("Google Sheets changed; reconcile before retry")
        rows = self._rows(frozen)
        if before_append is not None:
            before_append()
        self.gateway.append_table_rows(
            self.destination.spreadsheet_id,
            self.destination.tab_name,
            rows,
        )
        if self.inspect() != after:
            raise RetryableDestinationConflict("Google Sheets append could not be verified; reconcile")

