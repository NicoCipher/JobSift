"""Explicit, saved-evidence-only PostgreSQL upgrade. No source or destination calls."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from job_scout.domain.models import Job
from job_scout.greenhouse_identity import (
    bind_greenhouse_posting,
    greenhouse_vacancy_key,
    record_greenhouse_vacancy_history,
    vacancy_key_for_job,
)
from job_scout.storage.postgres import PostgresConnection, PostgresRepository


def upgrade(database_url: str, evidence: bytes, expected_sha256: str) -> dict:
    """Apply the additive schema and reconcile only operator-approved official records.

    The manifest is a frozen evidence input, not an inference operation. It must
    contain exact board, posting ID, official internal and requisition ID, URL,
    and aware original time. Unresolved IDs supply a hold, not a vacancy key.
    The transaction is serialized with ordinary repository writes.
    """
    import psycopg

    if hashlib.sha256(evidence).hexdigest() != expected_sha256:
        raise ValueError("saved evidence digest mismatch")
    data = json.loads(evidence)
    if data.get("source") != "greenhouse":
        raise ValueError("wrong evidence source")
    observed = datetime.fromisoformat(data["as_of"])
    if observed.utcoffset() is None or observed > datetime.now(UTC):
        raise ValueError("invalid evidence observation timestamp")
    board = data["board"]
    resolved = {}
    for item in data["official_identity_evidence"]:
        post = item["posting_id"]
        if item["board"] != board or post in resolved:
            raise ValueError("duplicate or foreign evidence posting")
        internal = item["internal_job_id"]
        if isinstance(internal, str) and internal.isascii() and internal.isdecimal():
            internal = int(internal)
        url = item.get("absolute_url") or f"https://job-boards.greenhouse.io/{board}/jobs/{post}"
        pair = greenhouse_vacancy_key(board, post, url, internal, item["requisition_id"])
        stamp = datetime.fromisoformat(item["first_published"])
        if not pair or stamp.utcoffset() is None or stamp > observed:
            raise ValueError("invalid original Greenhouse evidence")
        resolved[post] = (item, internal, pair[1], stamp)
    unresolved = data["unresolved_ids"]
    if len(set(unresolved)) != len(unresolved) or set(resolved) & set(unresolved):
        raise ValueError("invalid unresolved manifest")
    if set(data["known_posting_ids"]) != set(resolved) | set(unresolved):
        raise ValueError("incomplete evidence manifest")
    for post in unresolved:
        if not greenhouse_vacancy_key(board, post,
                f"https://job-boards.greenhouse.io/{board}/jobs/{post}", 1, "hold"):
            raise ValueError("invalid unresolved route")
    # Use the existing global write lock and the additive bootstrap in one
    # transaction; never mark old postings as newly seen/verified.
    with psycopg.connect(database_url, row_factory=psycopg.rows.dict_row) as raw:
        c = PostgresConnection(raw)
        c.execute("BEGIN IMMEDIATE")
        c.execute(Path(__file__).with_name("postgres_schema.sql").read_text())
        mapped = []
        absent = 0
        for post, (item, internal, key, stamp) in sorted(resolved.items()):
            bind_greenhouse_posting(c, board, post, key)
            canonical_stamp = stamp.astimezone(UTC).isoformat(timespec="microseconds")
            c.execute(
                "INSERT INTO greenhouse_vacancy_history(vacancy_key,first_published_at) "
                "VALUES (?,?) ON CONFLICT(vacancy_key) DO UPDATE SET "
                "first_published_at=excluded.first_published_at "
                "WHERE excluded.first_published_at < greenhouse_vacancy_history.first_published_at",
                (key, canonical_stamp),
            )
            row = c.execute(
                "SELECT id,payload_json FROM jobs WHERE source='greenhouse' "
                "AND source_board_id=? AND source_job_id=? FOR UPDATE", (board, post),
            ).fetchone()
            if row is None:
                # Pruned data need not be recreated. The identity ledger can
                # still connect historical link evidence to a future alias.
                absent += 1
                continue
            body = json.loads(row["payload_json"])
            job = Job.model_validate(body)
            if (job.source, job.source_board_id, job.source_job_id) != ("greenhouse", board, post):
                raise ValueError("stored posting identity mismatch")
            if greenhouse_vacancy_key(board, post, str(job.job_url), internal,
                                     item["requisition_id"]) != ("greenhouse-vacancy-v1", key):
                raise ValueError("stored posting URL is not exact official route")
            prior = vacancy_key_for_job(job)
            if prior is not None and prior[1] != key:
                raise ValueError("stored official identity conflicts with evidence")
            metadata = dict(job.raw_metadata)
            if any(field in metadata for field in ("greenhouse_internal_job_id",
                    "greenhouse_requisition_id")) and prior is None:
                raise ValueError("stored partial identity requires review")
            existing = metadata.get("first_published")
            if existing is not None and datetime.fromisoformat(existing) != stamp:
                raise ValueError("stored publication evidence conflicts")
            metadata.update(greenhouse_internal_job_id=internal,
                            greenhouse_requisition_id=item["requisition_id"],
                            first_published=item["first_published"])
            enriched = job.model_copy(update={"raw_metadata": metadata})
            body["raw_metadata"] = metadata
            c.execute("UPDATE jobs SET payload_json=? WHERE id=?",
                      (json.dumps(body, separators=(",", ":"), sort_keys=True), row["id"]))
            mapped.append(enriched)
        for post in unresolved:
            # Never overwrite a later independently verified identity.
            c.execute(
                "INSERT INTO greenhouse_unresolved_postings(board,posting_id) "
                "SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM greenhouse_vacancy_postings "
                "WHERE board=? AND posting_id=?) ON CONFLICT DO NOTHING",
                (board, post, board, post),
            )
        # The production resolver preserves originals and group delivery receipts.
        repository = object.__new__(PostgresRepository)
        repository._assign_groups_bulk_in_connection(c, mapped)
        record_greenhouse_vacancy_history(c, mapped, observed)
    return {"mapped_existing": len(mapped), "known_pruned_or_absent": absent,
            "verified_postings": len(resolved), "unresolved_manifest": len(unresolved),
            "distinct_vacancies": len({value[2] for value in resolved.values()})}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    print(json.dumps(upgrade(args.database_url, args.evidence.read_bytes(), args.sha256)))


if __name__ == "__main__":
    main()
