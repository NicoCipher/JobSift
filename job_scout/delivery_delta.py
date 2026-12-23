"""Measure confirmed newly visible links from private, already captured evidence."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from job_scout.delivery_destinations import ClientSheetDestination
from job_scout.domain.daily_batch import DailyBatchResult
from job_scout.export.batch_sheets import ClientSheetPublisher
from job_scout.history import source_identity
from job_scout.normalization.core import canonicalize_url
from job_scout.storage.daily_batches import paired_delivery_peer


def _time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("evidence timestamps require timezone")
    return timestamp


def _url(value: str) -> str:
    if not isinstance(value, str) or any(ch.isspace() or ord(ch) <= 31 for ch in value.strip()):
        raise ValueError("invalid link in delivery evidence")
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username is not None or parsed.port not in {None, 80, 443}
    ):
        raise ValueError("invalid link in delivery evidence")
    canonical = urlsplit(canonicalize_url(value))
    return canonical._replace(query=urlencode(sorted(parse_qsl(canonical.query, keep_blank_values=True), key=lambda pair: pair[0]))).geturl()


def _identity(url: str) -> str | tuple[str, str, str]:
    parsed = urlsplit(url)
    # The legacy and current public Greenhouse board hosts identify the same posting.
    if parsed.hostname == "boards.greenhouse.io":
        url = parsed._replace(netloc="job-boards.greenhouse.io").geturl()
    source, board, job = source_identity(url)
    if source and board and job:
        return source, board, job.lower() if source in {"ashby", "lever"} else job
    return url


class _CapturedSheet:
    """Only the existing publisher's read operations, backed by a local snapshot."""

    def __init__(self, snapshot: dict, destination: ClientSheetDestination):
        if (
            snapshot["complete"] is not True
            or snapshot["client_id"] != destination.client_id
            or snapshot["destination"] != destination.logical_uri
            or snapshot["config_sha256"] != destination.config_sha256
        ):
            raise ValueError("incomplete capture or mixed delivery destination")
        self.rows = snapshot["rows"]
        if not isinstance(self.rows, list) or not all(
            isinstance(row, list) and all(isinstance(cell, str) for cell in row) for row in self.rows
        ):
            raise ValueError("sheet capture rows must be arrays of strings")
        if not self.rows or tuple(self.rows[0]) != destination.header:
            raise ValueError("sheet capture does not match registered header")
        if any(len(row) > len(destination.header) for row in self.rows):
            raise ValueError("sheet capture exceeds registered header")
        self.destination = destination
        self.captured_at = _time(snapshot["captured_at"])

    def sheet_metadata(self, _spreadsheet_id: str) -> list[dict[str, object]]:
        return [{"sheet_id": self.destination.sheet_id, "title": self.destination.tab_name}]

    def read_table_rows(self, _spreadsheet_id: str, _tab_name: str) -> list[list[str]]:
        return self.rows

    def links(self) -> Counter[str]:
        column = self.destination.header.index(self.destination.column_mapping["Job Link"])
        return Counter(_url(row[column]) for row in self.rows[1:] if len(row) > column and row[column].strip())


def _confirmed(receipt: dict, destination: ClientSheetDestination, opening: datetime, closing: datetime):
    batch = DailyBatchResult.model_validate(receipt["batch"])
    if (
        batch.request.client_id != destination.client_id
        or batch.request.destination != destination.logical_uri
        or batch.request.destination_config_sha256 != destination.config_sha256
    ):
        raise ValueError("mixed batch destination")
    if batch.status != "delivered":
        return []
    if (
        not batch.generation_id or receipt["generation_id"] != batch.generation_id
        or batch.delivered_at is None or batch.delivered_at.utcoffset() is None
        or batch.assembled_at.utcoffset() is None
        or batch.assembled_at > batch.delivered_at
    ):
        raise ValueError("unbound delivery receipt")
    if not opening < batch.delivered_at <= closing:
        return []
    before = _CapturedSheet(receipt["before"], destination)
    after = _CapturedSheet(receipt["after"], destination)
    if not opening <= after.captured_at <= batch.delivered_at or before.captured_at > after.captured_at:
        raise ValueError("batch capture timestamps are outside the confirmation window")
    publisher = ClientSheetPublisher(batch, before, destination)
    frozen = receipt["frozen_rows"]
    if not isinstance(frozen, list) or not all(
        isinstance(row, dict) and isinstance(row.get("Job Link"), str) for row in frozen
    ):
        raise ValueError("invalid frozen export rows")
    planned = publisher.plan(frozen)
    journal = receipt["export_before_sha256"], receipt["export_after_sha256"]
    if (
        planned != journal or planned[0] == planned[1]
        or ClientSheetPublisher(batch, after, destination).inspect() != journal[1]
    ):
        raise ValueError("captured batch does not reproduce its confirmed journal")
    return [(_url(row["Job Link"]), item.delivery_group_id) for row, item in zip(frozen, batch.items, strict=True)]


def _prior_history(sections: list, destination: ClientSheetDestination, opening: datetime):
    required = {destination.client_id}
    if peer := paired_delivery_peer(destination.client_id, destination.logical_uri):
        required.add(peer)
    if not isinstance(sections, list):
        raise TypeError("missing opening history")
    clients: set[str] = set()
    links: set[str] = set()
    groups: set[str] = set()
    for section in sections:
        client = section["client_id"]
        if (
            client not in required or client in clients or section["complete"] is not True
            or _time(section["as_of"]) != opening
        ):
            raise ValueError("incomplete or mixed opening history")
        if not isinstance(section["links"], list) or not isinstance(section["delivery_group_ids"], list):
            raise TypeError("missing opening link/group history")
        clients.add(client)
        links.update(_url(link) for link in section["links"])
        for group in section["delivery_group_ids"]:
            if not isinstance(group, str) or not group.strip():
                raise ValueError("invalid prior delivery group")
            groups.add(group)
    if clients != required:
        raise ValueError("missing paired or local opening history")
    return links, groups


def reconcile(evidence: dict) -> dict:
    destination = ClientSheetDestination.model_validate(evidence["registration"])
    opening = _CapturedSheet(evidence["before"], destination)
    closing = _CapturedSheet(evidence["after"], destination)
    if opening.captured_at >= closing.captured_at:
        raise ValueError("invalid snapshot window")
    before, after = opening.links(), closing.links()
    history, groups = _prior_history(evidence["history"], destination, opening.captured_at)
    if not isinstance(evidence["receipts"], list):
        raise TypeError("missing delivery receipts")
    confirmed = {}
    batches = set()
    for receipt in evidence["receipts"]:
        batch_id = receipt["batch"]["batch_id"]
        if batch_id in batches:
            raise ValueError("duplicate batch receipt")
        batches.add(batch_id)
        for link, group in _confirmed(receipt, destination, opening.captured_at, closing.captured_at):
            confirmed.setdefault(link, set()).add(group)
    added = after.keys() - before.keys()
    prior_keys = {_identity(link) for link in before.keys() | history}
    new = []
    for link in sorted(added & confirmed.keys()):
        identity = _identity(link)
        if identity not in prior_keys and not groups.intersection(confirmed[link]):
            new.append(link)
            prior_keys.add(identity)
            groups.update(confirmed[link])
    return {
        "new_links": new,
        "unique_new": len(new),
        "added_without_confirmation": len(added - confirmed.keys()),
        "confirmed_missing_from_sheet": len(confirmed.keys() - after.keys()),
        "confirmed_already_present": len(confirmed.keys() & before.keys()),
        "confirmed_prior_or_duplicate": len(added & confirmed.keys()) - len(new),
        "duplicate_rows_added": sum((after - before).values()) - len(added),
        "rows_removed": sum((before - after).values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--include-links", action="store_true", help="include private URLs; redirect to a private file")
    args = parser.parse_args()
    try:
        result = reconcile(json.loads(args.evidence.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError, OSError):
        parser.exit(2, "Delivery evidence is missing, inconsistent, or could not be read. No result.\n")
    if not args.include_links:
        result.pop("new_links")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
