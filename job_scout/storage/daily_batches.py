"""Additive batch persistence over the existing posting/group/history repository."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid4, uuid5

from job_scout.collectors.workday import HPE_BOARD_ID
from job_scout.dedupe.resolver import DEDUPE_VERSION
from job_scout.domain.daily_batch import (
    BatchConflict,
    DailyBatchItem,
    DailyBatchRequest,
    DailyBatchResult,
    RetryableDestinationConflict,
)
from job_scout.domain.models import Job, JobLifecycle, JobMatch, MatchDecision
from job_scout.domain.review_preview import (
    REVIEW_MATCHING_SCOPE,
    REVIEW_PURPOSE,
    ReviewPreviewRequest,
    ReviewPreviewResult,
    receipt_generation,
)
from job_scout.normalization.company import employer_key
from job_scout.posting_freshness import (
    EMPLOYER_PUBLICATION_PROOF_TYPES,
    delivery_posting_freshness_disposition,
    requires_staged_employer_proof,
    requires_workable_employer_proof,
)
from job_scout.provider_delivery_policy import (
    greenhouse_export_link_held,
    known_duplicate_or_stale_export_link,
    source_publish_allowed,
)
from job_scout.storage.factory import postgres_database_url
from job_scout.storage.inventory_runs import latest_hpe_observation
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres

if TYPE_CHECKING:
    from job_scout.storage.sqlite import SQLiteRepository

BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_batches (
  batch_id TEXT PRIMARY KEY, generation_id TEXT, client_id TEXT NOT NULL, destination TEXT NOT NULL,
  idempotency_key TEXT NOT NULL, requested_quota INTEGER NOT NULL CHECK(requested_quota > 0),
  selected_count INTEGER NOT NULL CHECK(selected_count >= 0 AND selected_count <= requested_quota),
  shortfall INTEGER NOT NULL CHECK(shortfall = requested_quota - selected_count),
  status TEXT NOT NULL CHECK(status IN ('prepared','failed','delivered')),
  assembled_at TEXT NOT NULL, delivered_at TEXT,
  request_json TEXT NOT NULL, counts_json TEXT NOT NULL, dedupe_version TEXT NOT NULL,
  export_before_sha256 TEXT, export_after_sha256 TEXT, error TEXT,
  purpose TEXT NOT NULL DEFAULT 'verified' CHECK(purpose IN ('verified','needs_review')),
  preview_key TEXT UNIQUE,
  CHECK((purpose='verified' AND preview_key IS NULL) OR
        (purpose='needs_review' AND preview_key IS NOT NULL)),
  UNIQUE(client_id, destination, idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_batch_destination
  ON daily_batches(destination) WHERE export_after_sha256 IS NOT NULL AND status != 'delivered';
CREATE TABLE IF NOT EXISTS daily_batch_items (
  batch_id TEXT NOT NULL REFERENCES daily_batches(batch_id), ordinal INTEGER NOT NULL CHECK(ordinal>0),
  delivery_group_id TEXT NOT NULL,
  representative_job_id TEXT NOT NULL REFERENCES jobs(id),
  evidence_sha256 TEXT NOT NULL, matcher_version TEXT NOT NULL, export_row_json TEXT NOT NULL,
  PRIMARY KEY(batch_id, ordinal), UNIQUE(batch_id, delivery_group_id)
);
CREATE TABLE IF NOT EXISTS daily_batch_candidates (
  batch_id TEXT NOT NULL REFERENCES daily_batches(batch_id), job_id TEXT NOT NULL REFERENCES jobs(id),
  delivery_group_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, decision TEXT NOT NULL,
  disposition TEXT NOT NULL, PRIMARY KEY(batch_id, job_id)
);
"""


PAIRED_DELIVERY_GROUPS = frozenset({"nicocipher", "europe_software_remote_v1"})


def paired_delivery_peer(client_id: str, destination: str | None) -> str | None:
    if (
        client_id in PAIRED_DELIVERY_GROUPS
        and destination is not None
        and destination.startswith("client-sheet://")
    ):
        return next(iter(PAIRED_DELIVERY_GROUPS - {client_id}))
    return None


def require_paired_registered_sheet(client_id: str, destination: str) -> None:
    if client_id in PAIRED_DELIVERY_GROUPS and destination.startswith("gsheet:"):
        raise RetryableDestinationConflict(
            "paired delivery requires a registered client Sheet; legacy Sheet send is disabled"
        )


class _StrictPreSendHold(RetryableDestinationConflict):
    """Owned-journal scope refusal that precedes the network append call."""


class _ScopedObservationExpired(BatchConflict):
    """A degraded inventory window closed before release."""


class _PostingLifecycleHeld(BatchConflict):
    """The catalog has a closure observation; refuse a new append."""


class _OriginalPublicationHeld(BatchConflict):
    """The original-publication evidence prohibits a new write."""


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _chunks(values, size: int = 500):
    for start in range(0, len(values), size):
        yield values[start : start + size]


@dataclass(frozen=True)
class BatchCandidate:
    job: Job
    match: JobMatch
    group_id: str
    evidence_sha256: str
    employer_key: str
    historical: bool
    delivered: bool
    lifecycle: str
    employer_recently_delivered: bool = False
    greenhouse_pair_held: bool = False

    @property
    def lifecycle_blocks_publication(self) -> bool:
        return self.lifecycle in {JobLifecycle.CLOSED, JobLifecycle.POSSIBLY_CLOSED}


def posting_evidence(job: Job, match: JobMatch) -> str:
    payload = job.model_dump(mode="json")
    payload["eligible_countries"] = sorted(payload["eligible_countries"])
    # Collection bookkeeping is not job content. Hourly refreshes may change
    # these timestamps while a reviewed batch is waiting without changing the
    # posting itself.
    payload.pop("discovered_at", None)
    payload.pop("last_seen_at", None)
    match_payload = match.model_dump(mode="json")
    # Re-evaluating the same semantic match at a later time must not invalidate
    # an already prepared batch for another destination. The batch request
    # separately freezes its evaluation scope/time; delivery evidence should
    # change only when the posting or match result changes.
    match_payload.pop("evaluated_at", None)
    return digest([payload, match_payload])


@dataclass(frozen=True)
class _FrozenRowsWitness:
    batch_id: str
    generation_id: str | None
    identity: tuple[tuple[int, str, str, str, str], ...]
    raw_rows: tuple[str, ...]
    fingerprints: tuple[tuple[int, str, str, str, str, str], ...]


class DailyBatchStore:
    def __init__(self, repository: SQLiteRepository, *, initialize: bool = True):
        self.repository = repository
        if not initialize or getattr(repository, "initialized_only", False) is True:
            return
        with repository.connect() as connection:
            connection.executescript(BATCH_SCHEMA)
            # Serialize the legacy-column check, ALTER, and backfill. A second
            # initializer waits here, then re-reads the post-migration schema
            # instead of racing the same ALTER TABLE.
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(daily_batches)")
            }
            if "generation_id" not in columns:
                connection.execute("ALTER TABLE daily_batches ADD COLUMN generation_id TEXT")
            for row in connection.execute(
                "SELECT batch_id FROM daily_batches WHERE generation_id IS NULL"
            ).fetchall():
                connection.execute(
                    "UPDATE daily_batches SET generation_id=? WHERE batch_id=?",
                    (str(uuid4()), row["batch_id"]),
                )

    @staticmethod
    def _groups_for_jobs(c, job_ids: tuple[str, ...] | list[str]) -> dict[str, str]:
        groups: dict[str, str] = {}
        values = sorted(set(job_ids))
        for chunk in _chunks(values):
            placeholders = ",".join("?" for _ in chunk)
            rows = c.execute(
                "SELECT job_id,group_id FROM posting_delivery_groups "
                f"WHERE job_id IN ({placeholders})",
                chunk,
            ).fetchall()
            groups.update({row["job_id"]: row["group_id"] for row in rows})
        return groups

    @staticmethod
    def _delivered_groups(c, group_ids, client_id: str, destination: str) -> set[str]:
        delivered: set[str] = set()
        values = sorted(set(group_ids))
        for chunk in _chunks(values):
            placeholders = ",".join("?" for _ in chunk)
            rows = c.execute(
                "SELECT DISTINCT group_id FROM group_deliveries "
                f"WHERE group_id IN ({placeholders}) "
                "AND client_id=? AND destination=?",
                [*chunk, client_id, destination],
            ).fetchall()
            delivered.update(row["group_id"] for row in rows)
            peer = paired_delivery_peer(client_id, destination)
            if peer is not None:
                rows = c.execute(
                    "SELECT DISTINCT group_id FROM group_deliveries "
                    f"WHERE group_id IN ({placeholders}) AND ((client_id=? "
                    "AND substr(destination,1,15)='client-sheet://') OR "
                    "(client_id IN (?,?) AND substr(destination,1,7)='gsheet:'))",
                    [*chunk, peer, client_id, peer],
                ).fetchall()
                delivered.update(row["group_id"] for row in rows)
        return delivered

    @staticmethod
    def _historical_groups(
        c,
        group_ids,
        client_id: str,
        destination: str | None,
    ) -> set[str]:
        """Resolve group-level prior surfacing with one bounded read per chunk."""
        historical: set[str] = set()
        values = sorted(set(group_ids))
        for chunk in _chunks(values):
            placeholders = ",".join("?" for _ in chunk)
            destination_clause = ""
            parameters = [*chunk, client_id]
            if destination is not None:
                destination_clause = (
                    " OR EXISTS ("
                    "SELECT 1 FROM destination_observed_links d "
                    "WHERE d.client_id=? AND d.destination=? AND ("
                    "(d.source=j.source AND d.source_board_id=j.source_board_id "
                    "AND d.source_job_id=j.source_job_id) "
                    "OR d.normalized_url=j.canonical_url OR (j.source='recruitee' AND d.normalized_url=j.canonical_url || '/c/new')))"
                )
                parameters.extend([client_id, destination])
            peer = paired_delivery_peer(client_id, destination)
            history_scope = "h.client_id=?"
            if peer is not None:
                history_scope = "h.client_id IN (?,?)"
                parameters.insert(len(chunk) + 1, peer)
                destination_clause += (
                    " OR EXISTS (SELECT 1 FROM destination_observed_links p "
                    "WHERE ((p.client_id=? AND substr(p.destination,1,15)='client-sheet://') OR "
                    "(p.client_id IN (?,?) AND substr(p.destination,1,7)='gsheet:')) AND ("
                    "(p.source=j.source AND p.source_board_id=j.source_board_id "
                    "AND p.source_job_id=j.source_job_id) OR p.normalized_url=j.canonical_url OR (j.source='recruitee' AND p.normalized_url=j.canonical_url || '/c/new')))"
                )
                parameters.extend([peer, client_id, peer])
            rows = c.execute(
                "SELECT DISTINCT g.group_id "
                "FROM posting_delivery_groups g JOIN jobs j ON j.id=g.job_id "
                f"WHERE g.group_id IN ({placeholders}) AND ("
                "EXISTS (SELECT 1 FROM historical_job_links h "
                f"WHERE {history_scope} AND ("
                "(h.source=j.source AND h.source_board_id=j.source_board_id "
                "AND h.source_job_id=j.source_job_id) "
                "OR h.normalized_url=j.canonical_url OR (j.source='recruitee' AND h.normalized_url=j.canonical_url || '/c/new')))"
                f"{destination_clause})",
                parameters,
            ).fetchall()
            historical.update(row["group_id"] for row in rows)
        return historical

    def _candidates(
        self,
        c,
        client_id,
        job_ids,
        destination=None,
        match_scope_id: str | None = None,
        *, include_pair_holds: bool = True, include_history: bool = True,
    ):
        """Load candidate evidence in bounded batches instead of N+1 reads."""
        ordered_ids = sorted(job_ids)
        rows_by_job = {}
        for chunk in _chunks(ordered_ids):
            placeholders = ",".join("?" for _ in chunk)
            if match_scope_id is None:
                rows = c.execute(
                    "SELECT j.id AS job_id,j.payload_json,j.lifecycle,g.group_id,"
                    "m.decision,m.score,m.matched_reasons_json,"
                    "m.rejection_reasons_json,m.evaluated_at,m.matcher_version "
                    "FROM jobs j JOIN posting_delivery_groups g ON g.job_id=j.id "
                    "JOIN job_matches m ON m.job_id=j.id "
                    f"WHERE j.id IN ({placeholders}) AND m.client_id=?",
                    [*chunk, client_id],
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT j.id AS job_id,j.payload_json,j.lifecycle,g.group_id,"
                    "m.decision,m.score,m.matched_reasons_json,"
                    "m.rejection_reasons_json,m.evaluated_at,m.matcher_version "
                    "FROM jobs j JOIN posting_delivery_groups g ON g.job_id=j.id "
                    "JOIN scoped_job_matches m ON m.job_id=j.id "
                    f"WHERE j.id IN ({placeholders}) "
                    "AND m.client_id=? AND m.match_scope_id=?",
                    [*chunk, client_id, match_scope_id],
                ).fetchall()
            rows_by_job.update({row["job_id"]: row for row in rows})

        missing = [job_id for job_id in ordered_ids if job_id not in rows_by_job]
        if missing:
            raise BatchConflict(
                f"missing authoritative posting/match: {missing[0]}"
            )

        group_ids = [rows_by_job[job_id]["group_id"] for job_id in ordered_ids]
        historical_groups = (
            self._historical_groups(c, group_ids, client_id, destination)
            if include_history
            else set()
        )
        candidates = []
        for job_id in ordered_ids:
            row = rows_by_job[job_id]
            job = Job.model_validate_json(row["payload_json"])
            match = JobMatch(
                job_id=job_id,
                client_id=client_id,
                decision=row["decision"],
                score=row["score"],
                matched_reasons=json.loads(row["matched_reasons_json"]),
                rejection_reasons=json.loads(row["rejection_reasons_json"]),
                evaluated_at=row["evaluated_at"],
                matcher_version=row["matcher_version"],
            )
            group = row["group_id"]
            candidates.append(
                BatchCandidate(
                    job=job,
                    match=match,
                    group_id=group,
                    evidence_sha256=posting_evidence(job, match),
                    employer_key=employer_key(job),
                    historical=group in historical_groups,
                    delivered=False,
                    lifecycle=row["lifecycle"],
                )
            )
        if not include_pair_holds:
            return candidates
        from job_scout.greenhouse_pair import pair_holds

        held = pair_holds(c, [v.job for v in candidates])
        return [replace(v, greenhouse_pair_held=v.job.id in held) for v in candidates]

    def evidence_digest(
        self,
        client_id: str,
        job_ids: tuple[str, ...],
        *,
        match_scope_id: str | None = None,
    ) -> str:
        """Capture current authoritative rows for an explicit match scope when provided."""
        if len(set(job_ids)) != len(job_ids):
            raise BatchConflict("candidate IDs must be unique")
        with self.repository.connect() as c:
            c.execute("BEGIN")
            return self._digest(
                self._candidates(
                    c,
                    client_id,
                    job_ids,
                    match_scope_id=match_scope_id,
                    include_pair_holds=False,
                    # Posting/match digests exclude history/observation state.
                    # Preparation and final pre-append re-read it authoritatively
                    # under the writer lock; do not transfer it twice.
                    include_history=False,
                )
            )

    @staticmethod
    def _digest(candidates):
        return digest([(v.job.id, v.evidence_sha256) for v in candidates])

    @staticmethod
    def _load(c, batch_id, *, preview=False):
        row = c.execute("SELECT * FROM daily_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if row is None:
            raise BatchConflict("batch not found")
        purpose = row["purpose"] if "purpose" in set(row.keys()) else "verified"
        if preview:
            if purpose != REVIEW_PURPOSE:
                raise BatchConflict("not a Review preview batch")
            request = ReviewPreviewRequest.model_validate_json(row["request_json"])
            if (
                row["generation_id"] != receipt_generation(request)
                or batch_id != str(uuid5(NAMESPACE_URL, canonical([REVIEW_PURPOSE, request.preview_key])))
                or request.preview_key != row["preview_key"]
                or request.client_id != row["client_id"]
                or request.destination != row["destination"]
                or request.idempotency_key != row["idempotency_key"]
                or row["selected_count"] != 1
                or row["requested_quota"] != 1
                or row["shortfall"] != 0
                or json.loads(row["counts_json"]) != {"preview_rows": 1}
            ):
                raise BatchConflict("Review preview receipt identity changed")
            return ReviewPreviewResult(
                batch_id=batch_id, generation_id=row["generation_id"], request=request,
                status=row["status"], assembled_at=row["assembled_at"],
                delivered_at=row["delivered_at"], error=row["error"],
            )
        if purpose != "verified":
            raise BatchConflict("ordinary delivery cannot read a Review preview receipt")
        # Batch status only exposes item metadata. Frozen export rows can
        # contain long descriptions and are read separately by review/delivery.
        items = c.execute(
            "SELECT ordinal,delivery_group_id,representative_job_id,evidence_sha256,matcher_version "
            "FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
            (batch_id,),
        ).fetchall()
        try:
            generation_id = row["generation_id"]
        except (IndexError, KeyError):
            # Read-only inspection may encounter a pre-migration database.
            # Normal store construction migrates/backfills before loading.
            generation_id = None
        return DailyBatchResult(
            batch_id=batch_id,
            generation_id=generation_id,
            request=json.loads(row["request_json"]),
            status=row["status"],
            assembled_at=row["assembled_at"],
            delivered_at=row["delivered_at"],
            counts=json.loads(row["counts_json"]),
            selected_count=row["selected_count"],
            shortfall=row["shortfall"],
            dedupe_version=row["dedupe_version"],
            error=row["error"],
            items=tuple(
                DailyBatchItem(**{k: item[k] for k in DailyBatchItem.model_fields})
                for item in items
            ),
        )

    def get(self, batch_id, *, preview=False):
        with self.repository.connect() as c:
            return self._load(c, batch_id, preview=preview)

    def export_journal(
        self, batch_id: str, *, expected_generation_id: str | None = None
    ) -> tuple[str | None, str | None]:
        """Return frozen destination digests for one exact batch generation."""
        with self.repository.connect() as c:
            row = c.execute(
                "SELECT generation_id,export_before_sha256,export_after_sha256 "
                "FROM daily_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        if row is None:
            raise BatchConflict("batch not found")
        if (
            expected_generation_id is not None
            and row["generation_id"] != expected_generation_id
        ):
            raise BatchConflict("batch revision changed")
        return row["export_before_sha256"], row["export_after_sha256"]

    def remove_prepared_items(
        self,
        batch_id: str,
        ordinals: tuple[int, ...],
        *,
        expected_generation_id: str | None,
    ) -> DailyBatchResult:
        """Remove operator-rejected rows from an unpublished prepared batch.

        The mutation is generation-bound so a review decision cannot silently
        apply to a newer batch revision. Candidate evidence remains immutable;
        removed representatives are retained in the candidate journal with an
        explicit operator_removed disposition.
        """
        if expected_generation_id is None:
            raise BatchConflict("batch generation missing")
        requested = tuple(sorted(set(ordinals)))
        if not requested:
            return self.get(batch_id)
        if any(value < 1 for value in requested):
            raise BatchConflict("review item ordinals must be positive")

        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            result = self._load(c, batch_id)
            if result.generation_id != expected_generation_id:
                raise BatchConflict("batch revision changed")
            from job_scout.strict_release_guard import check_locked_scope

            check_locked_scope(c, result.request, batch_id, generation_id=expected_generation_id)
            journal = c.execute(
                "SELECT status,delivered_at,export_before_sha256,export_after_sha256 "
                "FROM daily_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if (
                journal is None
                or journal["status"] != "prepared"
                or journal["delivered_at"] is not None
                or journal["export_before_sha256"] is not None
                or journal["export_after_sha256"] is not None
            ):
                raise BatchConflict("only an unpublished prepared batch can be edited")

            rows = c.execute(
                "SELECT * FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
                (batch_id,),
            ).fetchall()
            known = {int(row["ordinal"]) for row in rows}
            unknown = set(requested) - known
            if unknown:
                raise BatchConflict("review selection contains an unknown batch item")
            if len(requested) >= len(rows):
                raise BatchConflict("cannot remove every job; discard the batch instead")

            removed = [row for row in rows if int(row["ordinal"]) in requested]
            kept = [row for row in rows if int(row["ordinal"]) not in requested]
            removed_job_ids = [row["representative_job_id"] for row in removed]

            if removed_job_ids:
                placeholders = ",".join("?" for _ in removed_job_ids)
                c.execute(
                    "UPDATE daily_batch_candidates SET disposition='operator_removed' "
                    f"WHERE batch_id=? AND job_id IN ({placeholders})",
                    [batch_id, *removed_job_ids],
                )

            c.execute("DELETE FROM daily_batch_items WHERE batch_id=?", (batch_id,))
            c.executemany(
                "INSERT INTO daily_batch_items VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        batch_id,
                        ordinal,
                        row["delivery_group_id"],
                        row["representative_job_id"],
                        row["evidence_sha256"],
                        row["matcher_version"],
                        row["export_row_json"],
                    )
                    for ordinal, row in enumerate(kept, 1)
                ],
            )
            counts = result.counts.model_copy(update={"selected_groups": len(kept)})
            new_generation = str(uuid4())
            updated = c.execute(
                "UPDATE daily_batches SET generation_id=?,selected_count=?,shortfall=?,"
                "counts_json=? WHERE batch_id=? AND generation_id=?",
                (
                    new_generation,
                    len(kept),
                    result.request.requested_quota - len(kept),
                    counts.model_dump_json(),
                    batch_id,
                    expected_generation_id,
                ),
            )
            if updated.rowcount != 1:
                raise BatchConflict("batch revision changed")
            return self._load(c, batch_id)

    def discard_prepared(
        self, batch_id: str, *, expected_generation_id: str | None
    ) -> DailyBatchResult:
        """Delete only the exact unpublished generation the caller already loaded."""
        if expected_generation_id is None:
            raise BatchConflict("batch generation missing")
        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT generation_id,status,delivered_at,export_after_sha256 "
                "FROM daily_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise BatchConflict("batch not found")
            if row["generation_id"] != expected_generation_id:
                raise BatchConflict("batch revision changed")
            if (
                row["status"] not in {"prepared", "failed"}
                or row["delivered_at"] is not None
                or row["export_after_sha256"] is not None
            ):
                raise BatchConflict("only an unpublished batch can be discarded")
            result = self._load(c, batch_id)
            c.execute(
                "DELETE FROM daily_batch_candidates WHERE batch_id=? AND EXISTS "
                "(SELECT 1 FROM daily_batches WHERE batch_id=? AND generation_id=?)",
                (batch_id, batch_id, expected_generation_id),
            )
            c.execute(
                "DELETE FROM daily_batch_items WHERE batch_id=? AND EXISTS "
                "(SELECT 1 FROM daily_batches WHERE batch_id=? AND generation_id=?)",
                (batch_id, batch_id, expected_generation_id),
            )
            deleted = c.execute(
                "DELETE FROM daily_batches WHERE batch_id=? AND generation_id=?",
                (batch_id, expected_generation_id),
            ).rowcount
            if deleted != 1:
                raise BatchConflict("batch revision changed")
            return result

    def discard_stale_manual_export(
        self,
        batch_id: str,
        *,
        expected_generation_id: str | None,
        observed_destination_digest: str,
    ) -> DailyBatchResult:
        """Discard a stale failed CSV batch only when its journal proves no write occurred.

        The caller must hold the destination lock while obtaining the observed
        digest and invoking this method. Sheet destinations must use reconciliation.
        """
        if expected_generation_id is None:
            raise BatchConflict("batch generation missing")
        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT generation_id,status,error,delivered_at,export_before_sha256,"
                "export_after_sha256 FROM daily_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise BatchConflict("batch not found")
            if row["generation_id"] != expected_generation_id:
                raise BatchConflict("batch revision changed")
            if (
                row["status"] != "failed"
                or row["delivered_at"] is not None
                or not (row["error"] or "").startswith(
                    "prepared posting is no longer fresh at delivery:"
                )
                or row["export_before_sha256"] is None
                or row["export_after_sha256"] is None
            ):
                raise BatchConflict("batch is not an unpublished stale manual export")
            if observed_destination_digest != row["export_before_sha256"]:
                raise BatchConflict(
                    "manual CSV destination changed; reconcile before retry"
                )
            result = self._load(c, batch_id)
            c.execute("DELETE FROM daily_batch_candidates WHERE batch_id=?", (batch_id,))
            c.execute("DELETE FROM daily_batch_items WHERE batch_id=?", (batch_id,))
            deleted = c.execute(
                "DELETE FROM daily_batches WHERE batch_id=? AND generation_id=?",
                (batch_id, expected_generation_id),
            ).rowcount
            if deleted != 1:
                raise BatchConflict("batch revision changed")
            return result

    def recover_unresolved(self, client_id: str, destination: str) -> DailyBatchResult | None:
        """Resolve safe stale failures and return the next batch requiring action.

        State machine, evaluated under one write lock:
        - stale final-freshness failure + no journal/delivery -> delete and continue;
        - prepared -> return for release;
        - any journaled non-delivered batch -> return for reconciliation;
        - every other failed/no-journal batch -> leave durable and ignore here.
        """
        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            while True:
                row = c.execute(
                    "SELECT batch_id,status,error,delivered_at,export_before_sha256,"
                    "export_after_sha256 FROM daily_batches "
                    "WHERE client_id=? AND destination=? AND status!='delivered' "
                    "AND (status='prepared' OR export_before_sha256 IS NOT NULL "
                    "OR export_after_sha256 IS NOT NULL "
                    "OR (status='failed' AND delivered_at IS NULL "
                    "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) "
                    "ORDER BY assembled_at,batch_id LIMIT 1",
                    (client_id, destination),
                ).fetchone()
                if row is None:
                    return None
                stale_unpublished = (
                    row["status"] == "failed"
                    and (row["error"] or "").startswith(
                        "prepared posting is no longer fresh at delivery:"
                    )
                    and row["delivered_at"] is None
                    and row["export_before_sha256"] is None
                    and row["export_after_sha256"] is None
                )
                if not stale_unpublished:
                    return self._load(c, row["batch_id"])
                batch_id = row["batch_id"]
                self._load(c, batch_id)
                c.execute("DELETE FROM daily_batch_candidates WHERE batch_id=?", (batch_id,))
                c.execute("DELETE FROM daily_batch_items WHERE batch_id=?", (batch_id,))
                c.execute("DELETE FROM daily_batches WHERE batch_id=?", (batch_id,))

    def export_rows(self, batch_id: str) -> list[dict[str, str]]:
        """Return the frozen rows for operator review, never mutable current postings."""
        with self.repository.connect() as c:
            result = self._load(c, batch_id)
            return self._frozen_rows(c, result)

    @staticmethod
    def _frozen_rows(
        c, result: DailyBatchResult | ReviewPreviewResult, *,
        capture: list[_FrozenRowsWitness] | None = None,
        cached: _FrozenRowsWitness | None = None,
    ) -> list[dict[str, str]]:
        if isinstance(result, ReviewPreviewResult):
            return [result.request.row.export()]
        if getattr(c, "is_postgres", False) and (capture is not None or cached is not None):
            identity = tuple(
                (item.ordinal, item.delivery_group_id, item.representative_job_id,
                 item.evidence_sha256, item.matcher_version)
                for item in result.items
            )
            # The two finalizer phases hold independent transactions. Ask
            # Postgres to re-read the exact ordered row metadata and SHA-256
            # of the persisted raw JSON before reusing immutable local bytes.
            if cached is not None:
                if (
                    cached.batch_id != result.batch_id
                    or cached.generation_id != result.generation_id
                    or cached.identity != identity
                    or len(cached.raw_rows) != result.selected_count
                ):
                    raise RetryableDestinationConflict("frozen export rows changed; reconcile before retry")
                projected = c.execute(
                    "SELECT ordinal,delivery_group_id,representative_job_id,evidence_sha256,"
                    "matcher_version,encode(sha256(convert_to(export_row_json,'UTF8')),'hex') AS row_sha256 "
                    "FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
                    (result.batch_id,),
                ).fetchall()
                if tuple(tuple(row) for row in projected) == cached.fingerprints:
                    # Reparse raw bytes; the earlier planner received separate
                    # dictionaries and must not mutate the cached witness.
                    return [json.loads(raw) for raw in cached.raw_rows]
                # Never append a different raw image under the first phase's
                # journal. Keep the exact existing journal for reconciliation.
                raise RetryableDestinationConflict("frozen export rows changed; reconcile before retry")
            if capture is not None:
                observed = c.execute(
                    "SELECT ordinal,delivery_group_id,representative_job_id,evidence_sha256,"
                    "matcher_version,export_row_json FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
                    (result.batch_id,),
                ).fetchall()
                raw_rows = tuple(row[5] for row in observed)
                if len(raw_rows) != result.selected_count:
                    raise BatchConflict("batch items do not match the selected count")
                if tuple(tuple(row)[:5] for row in observed) != identity:
                    raise RetryableDestinationConflict("frozen export rows changed; reconcile before retry")
                capture.append(_FrozenRowsWitness(
                    result.batch_id, result.generation_id, identity, raw_rows,
                    tuple((*item, hashlib.sha256(raw.encode("utf-8")).hexdigest())
                          for item, raw in zip(identity, raw_rows)),
                ))
                return [json.loads(raw) for raw in raw_rows]
        # Recovery in another invocation (or SQLite): use the original
        # authoritative full read and existing journal rules.
        rows = [
            json.loads(row[0])
            for row in c.execute(
                "SELECT export_row_json FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
                (result.batch_id,),
            )
        ]
        if len(rows) != result.selected_count:
            raise BatchConflict("batch items do not match the selected count")
        return rows

    @staticmethod
    def review_readonly(
        database: str, batch_id: str
    ) -> tuple[DailyBatchResult, list[dict[str, str]]]:
        """Read a prepared snapshot from the explicitly selected backend without mutation."""
        database_url = postgres_database_url()
        if database_url is not None:
            try:
                import psycopg
                from psycopg.rows import dict_row

                from job_scout.storage.postgres import PostgresConnection
            except ImportError as error:
                raise RuntimeError(
                    "install job-scout[postgres] for Neon/Postgres persistence"
                ) from error

            raw = None
            try:
                raw = connect_postgres(
                    "batch_review", database_url,
                    row_factory=dict_row,
                    autocommit=False,
                    connect_timeout=5,
                )
                connection = PostgresConnection(raw)
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SET LOCAL statement_timeout = '5s'")
                result = DailyBatchStore._load(connection, batch_id)
                rows = DailyBatchStore._frozen_rows(connection, result)
                raw.rollback()
                return result, rows
            except (psycopg.Error, NeonTransferAdmissionHeld) as error:
                if raw is not None:
                    raw.rollback()
                raise sqlite3.DatabaseError(str(error)) from error
            finally:
                if raw is not None:
                    raw.close()

        uri = Path(database).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            result = DailyBatchStore._load(connection, batch_id)
            return result, DailyBatchStore._frozen_rows(connection, result)

    @staticmethod
    def _assert_ordinary_destination(c, request):
        from job_scout.delivery_destinations import reject_preview_target

        reject_preview_target(c, request.client_id, request.destination)

    def prepare(self, request, assemble):
        from job_scout.strict_release_guard import check_locked_preparation

        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            self._assert_ordinary_destination(c, request)
            old = c.execute(
                "SELECT batch_id,request_json FROM daily_batches "
                "WHERE client_id=? AND destination=? AND idempotency_key=?",
                (request.client_id, request.destination, request.idempotency_key),
            ).fetchone()
            request_json = canonical(request.model_dump(mode="json"))
            if old:
                stored_request_json = canonical(
                    DailyBatchRequest.model_validate_json(
                        old["request_json"]
                    ).model_dump(mode="json")
                )
                if stored_request_json != request_json:
                    raise BatchConflict("idempotency key reused with incompatible request")
                return self._load(c, old["batch_id"])
            self._verify_managed_publication_scope(c, request)
            if request.include_needs_review and request.destination_id is not None:
                # Mode transitions and new batch creation share this write lock.
                # The runner may have selected review mode from a stale snapshot.
                has_profiles = c.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='client_delivery_profiles'"
                ).fetchone()
                if has_profiles is not None:
                    profile = c.execute(
                        "SELECT delivery_mode FROM client_delivery_profiles "
                        "WHERE client_id=? AND destination_id=?",
                        (request.client_id, request.destination_id),
                    ).fetchone()
                    if profile is not None and profile["delivery_mode"] == "auto":
                        raise BatchConflict(
                            "Cannot prepare a review-mode batch for automatic "
                            "delivery. Reload the delivery profile and retry."
                        )
            candidates = self._candidates(
                c,
                request.client_id,
                request.candidate_job_ids,
                request.destination,
                request.match_scope_id,
            )
            if self._digest(candidates) != request.evidence_sha256:
                raise BatchConflict("candidate evidence changed; capture an explicit new scope")
            recent_employers: set[str] = set()
            if request.employer_cooldown_days:
                cutoff = (datetime.now(UTC) - timedelta(days=request.employer_cooldown_days)).isoformat()
                delivered_jobs = c.execute(
                    "SELECT j.payload_json FROM group_deliveries d "
                    "JOIN jobs j ON j.id=d.job_id "
                    "WHERE d.client_id=? AND d.destination=? AND d.exported_at>=?",
                    (request.client_id, request.destination, cutoff),
                ).fetchall()
                recent_employers = {
                    employer_key(Job.model_validate_json(row[0])) for row in delivered_jobs
                }

            delivered_groups = self._delivered_groups(
                c,
                (v.group_id for v in candidates),
                request.client_id,
                request.destination,
            )
            scoped = [
                replace(
                    v,
                    delivered=v.group_id in delivered_groups,
                    # Guard parent aliases only after binding exact typed evidence.
                    # Missing/invalid provider proof is a proof hold, not proof
                    # that the job appears in delivery history.
                    historical=v.historical or (
                        self._has_bound_employer_proof(request, v.job)
                        and self._employer_history_held(c, v.job)
                    ),
                    employer_recently_delivered=v.employer_key in recent_employers,
                )
                for v in candidates
            ]
            counts, chosen, dispositions, rows = assemble(request, scoped)
            batch_id = str(
                uuid5(
                    NAMESPACE_URL,
                    canonical(
                        [
                            "daily-batch-v1",
                            request.client_id,
                            request.destination,
                            request.idempotency_key,
                        ]
                    ),
                )
            )
            check_locked_preparation(c, request)
            c.execute(
                "INSERT INTO daily_batches (batch_id,generation_id,client_id,destination,idempotency_key,"
                "requested_quota,selected_count,shortfall,status,assembled_at,request_json,"
                "counts_json,dedupe_version) VALUES (?,?,?,?,?,?,?,?,'prepared',?,?,?,?)",
                (
                    batch_id,
                    str(uuid4()),
                    request.client_id,
                    request.destination,
                    request.idempotency_key,
                    request.requested_quota,
                    len(chosen),
                    request.requested_quota - len(chosen),
                    datetime.now(UTC).isoformat(),
                    request_json,
                    counts.model_dump_json(),
                    DEDUPE_VERSION,
                ),
            )
            c.executemany(
                "INSERT INTO daily_batch_items VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        batch_id,
                        n,
                        v.group_id,
                        v.job.id,
                        v.evidence_sha256,
                        v.match.matcher_version,
                        canonical(export),
                    )
                    for n, (v, export) in enumerate(zip(chosen, rows), 1)
                ],
            )
            c.executemany(
                "INSERT INTO daily_batch_candidates VALUES (?,?,?,?,?,?)",
                [
                    (
                        batch_id,
                        v.job.id,
                        v.group_id,
                        v.evidence_sha256,
                        v.match.decision.value,
                        dispositions[v.job.id],
                    )
                    for v in scoped
                ],
            )
            return self._load(c, batch_id)

    @staticmethod
    def _verify_observation_window(result):
        expires_at = result.request.observation_expires_at
        if expires_at is not None and datetime.now(UTC) >= expires_at:
            raise _ScopedObservationExpired(
                "prepared posting is no longer fresh at delivery: source observation expired"
            )

    @staticmethod
    def _has_bound_employer_proof(request, job):
        proof = request.publication_proof_for(job.id, job.source)
        return isinstance(proof, EMPLOYER_PUBLICATION_PROOF_TYPES) and proof.matches(job)

    @staticmethod
    def _employer_history_held(c, job, *, batch_id=None):
        if job.source == "gem":
            from job_scout.gem_publication import gem_history_hold

            return gem_history_hold(c, job, batch_id=batch_id)
        if job.source == "recruitee":
            from job_scout.recruitee_publication import recruitee_history_hold

            return recruitee_history_hold(c, job, batch_id=batch_id)
        if job.source in {"personio", "breezy"}:
            from job_scout.exact_optional_publication import optional_page_history_hold

            return optional_page_history_hold(c,job,batch_id=batch_id)
        if job.source in {"teamtailor", "pinpoint"}:
            from job_scout.teamtailor_publication import exact_ad_history_hold

            return exact_ad_history_hold(c, job, batch_id=batch_id)
        if requires_workable_employer_proof(job):
            from job_scout.workable_publication import workable_history_hold

            return workable_history_hold(c, job, batch_id=batch_id)
        return False

    @staticmethod
    def _verify_posting_freshness(request, job, evaluated_at):
        strict = request.requires_publication_proof(job.source) or requires_staged_employer_proof(job)
        value = delivery_posting_freshness_disposition(
            job=job, proof=request.publication_proof_for(job.id, job.source),
            require_original_proof=strict, max_age_hours=request.max_posting_age_hours,
            unknown_policy=request.unknown_posting_age_policy, evaluated_at=evaluated_at,
        )
        if value is not None:
            error_type = _OriginalPublicationHeld if strict else BatchConflict
            raise error_type(f"prepared posting is no longer fresh at delivery: {value}")

    @staticmethod
    def _check_peer_uncertain(c, result):
        """Refuse an overlapping journal rather than double-send across the two Sheets."""
        peer = paired_delivery_peer(result.request.client_id, result.request.destination)
        if peer is None:
            return
        columns = {r["name"] for r in c.execute("PRAGMA table_info(daily_batches)")}
        for chunk in _chunks(tuple(i.representative_job_id for i in result.items)):
            placeholders = ",".join("?" for _ in chunk)
            if "preview_key" in columns:
                preview = c.execute(
                    "SELECT 1 FROM daily_batches b JOIN jobs j ON b.preview_key="
                    "(? || '|' || j.source || '|' || j.source_board_id || '|' || j.source_job_id) "
                    "WHERE b.purpose='needs_review' AND b.status!='delivered' "
                    "AND b.export_after_sha256 IS NOT NULL "
                    f"AND j.id IN ({placeholders}) LIMIT 1",
                    [REVIEW_MATCHING_SCOPE, *chunk],
                ).fetchone()
                if preview:
                    raise RetryableDestinationConflict(
                        "overlapping uncertain Review preview; reconcile it first"
                    )
            hit = c.execute(
                "SELECT 1 FROM daily_batches b "
                "JOIN daily_batch_items i ON i.batch_id=b.batch_id "
                "JOIN jobs p ON p.id=i.representative_job_id "
                "JOIN jobs j ON (p.id=j.id OR p.canonical_url=j.canonical_url OR "
                "(p.source=j.source AND p.source_board_id=j.source_board_id "
                "AND p.source_job_id=j.source_job_id)) "
                "WHERE ((b.client_id=? AND substr(b.destination,1,15)='client-sheet://') OR "
                "(b.client_id IN (?,?) AND substr(b.destination,1,7)='gsheet:')) "
                "AND b.status!='delivered' AND b.export_after_sha256 IS NOT NULL "
                f"AND j.id IN ({placeholders}) LIMIT 1",
                [peer, result.request.client_id, peer, *chunk],
            ).fetchone()
            if hit is None:
                hit = c.execute(
                    "SELECT 1 FROM daily_batches b "
                    "JOIN daily_batch_items i ON i.batch_id=b.batch_id "
                    "LEFT JOIN posting_delivery_groups pg ON pg.job_id=i.representative_job_id "
                    "JOIN posting_delivery_groups g "
                    "ON g.group_id=i.delivery_group_id OR g.group_id=pg.group_id "
                    "WHERE ((b.client_id=? AND substr(b.destination,1,15)='client-sheet://') OR "
                    "(b.client_id IN (?,?) AND substr(b.destination,1,7)='gsheet:')) "
                    "AND b.status!='delivered' AND b.export_after_sha256 IS NOT NULL "
                    f"AND g.job_id IN ({placeholders}) LIMIT 1",
                    [peer, result.request.client_id, peer, *chunk],
                ).fetchone()
            if hit is not None:
                raise RetryableDestinationConflict(
                    "paired Sheet has an overlapping uncertain append; reconcile it first"
                )

    @staticmethod
    def _verify_managed_publication_scope(c, request, *, expected_profile_control_sha256=None):
        from job_scout.compact_core_proof import CoreCompactPublicationProof
        from job_scout.mandatory_only_match import blank_optional_preferences

        mandatory_only = any(isinstance(p, CoreCompactPublicationProof) and p.mandatory_only_verified is not None
                             for p in request.employer_publication_proofs or ())
        if mandatory_only and (not request.destination.startswith("client-sheet://")
                               or not (request.brief_revision_id or "").startswith("operator-r")):
            raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: mandatory-only scope missing")
        # Only the new managed producer path pins an actual operator revision.
        # Disposable legacy proof fixtures and ordinary batches are unchanged.
        if (
            not request.destination.startswith("client-sheet://")
            or not (request.brief_revision_id or "").startswith("operator-r")
            or not (
                request.managed_proof_delivery_mode is not None
                or request.ashby_publication_proofs
                or any(p.source in {"teamtailor", "pinpoint", "gem", "recruitee", "workable", "personio", "breezy"}
                       for p in request.employer_publication_proofs or ())
                or any(p.source in {"lever", "smartrecruiters"} for p in request.employer_publication_proofs or ())
            )
        ):
            if expected_profile_control_sha256 is not None:
                raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: automatic control scope missing")
            return
        from job_scout.operator_clients import provisioning_payload_sha256

        managed = c.execute(
            "SELECT client_id,destination_id,sourcing_plan_id,brief_revision,brief_sha256,search_brief_json "
            "FROM operator_clients WHERE client_id=? AND destination_id=?",
            (request.client_id, request.destination_id),
        ).fetchone()
        if expected_profile_control_sha256 is not None:
            from job_scout.delivery_profiles import ClientDeliveryProfileStore

            if (request.managed_proof_delivery_mode != "auto" or type(expected_profile_control_sha256) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_profile_control_sha256)):
                raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: automatic control scope invalid")
            profile = ClientDeliveryProfileStore._select(c,request.client_id,request.destination_id)
        else:
            profile = c.execute(
                "SELECT sourcing_plan_id,status,delivery_mode FROM client_delivery_profiles "
                "WHERE client_id=? AND destination_id=?",
                (request.client_id, request.destination_id),
            ).fetchone()
        from job_scout.delivery_destinations import ClientSheetDestinationStore

        destination_row = c.execute(
            "SELECT * FROM client_sheet_destinations WHERE client_id=? AND destination_id=?",
            (request.client_id, request.destination_id),
        ).fetchone()
        # The existing registered-destination decoder supports the genuine
        # legacy schema that predates the purpose column. Never infer a
        # verified purpose from a projected or partially loaded row.
        destination = ClientSheetDestinationStore._from_row(destination_row) if destination_row is not None else None
        if (
            managed is None or profile is None or destination is None
            or request.brief_revision_id != f"operator-r{managed['brief_revision']}"
            or request.brief_sha256 != managed["brief_sha256"]
            or provisioning_payload_sha256(json.loads(managed["search_brief_json"])) != request.brief_sha256
            or managed["sourcing_plan_id"] != profile["sourcing_plan_id"]
            or not (request.evidence_scope_id or "").startswith(managed["sourcing_plan_id"] + ":")
            or profile["status"] != "active" or profile["delivery_mode"] != (request.managed_proof_delivery_mode or "review")
            or destination.status != "ready" or destination.purpose != "verified"
            or destination.config_sha256 != request.destination_config_sha256
        ):
            raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: managed proof scope changed")
        if expected_profile_control_sha256 is not None:
            from job_scout.headcount_precharged_verification import recurring_profile_control_sha256

            if recurring_profile_control_sha256(ClientDeliveryProfileStore._from_row(profile),
                    destination.config_sha256) != expected_profile_control_sha256:
                raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: automatic controls changed")
        if mandatory_only:
            from job_scout.domain.models import SearchBrief

            current_brief = SearchBrief.model_validate_json(managed["search_brief_json"])
            if not blank_optional_preferences(current_brief):
                raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: optional preferences changed")
            return current_brief
        return None

    def _verify_selected(self, c, result, *, expected_profile_control_sha256=None, static_auto_control=None):
        if (result.request.static_auto_prepared is not None) != (static_auto_control is not None):
            raise RetryableDestinationConflict("static automatic prepared commitment held")
        if static_auto_control is not None:
            from job_scout.strict_release_guard import check_static_auto_control

            check_static_auto_control(c, result, static_auto_control, now=datetime.now(UTC))
        current_brief = self._verify_managed_publication_scope(c, result.request,
            **({"expected_profile_control_sha256": expected_profile_control_sha256}
               if expected_profile_control_sha256 is not None else {}))
        self._verify_observation_window(result)
        candidates = self._candidates(
            c,
            result.request.client_id,
            tuple(i.representative_job_id for i in result.items),
            result.request.destination,
            result.request.match_scope_id,
        )
        expected = {i.representative_job_id: i.evidence_sha256 for i in result.items}
        if len({v.group_id for v in candidates}) != len(candidates):
            raise BatchConflict("prepared groups merged; selection cannot be silently changed")
        delivered_groups = self._delivered_groups(
            c,
            (v.group_id for v in candidates),
            result.request.client_id,
            result.request.destination,
        )
        if result.request.destination_id is not None and any(
            (v.job.source, v.job.source_board_id) == ("workday", HPE_BOARD_ID)
            for v in candidates
        ):
            hpe = latest_hpe_observation(c)
            if hpe is not None and hpe["status"] != "success":
                raise BatchConflict(
                    "prepared posting is no longer fresh at delivery: HPE refresh incomplete"
                )
        from job_scout.compact_core_proof import CoreCompactPublicationProof, requires_compact_proof
        from job_scout.posting_freshness import (
            EMPLOYER_PUBLICATION_PROOF_TYPES,
            AshbyPublicationProof,
        )

        for v in candidates:
            if static_auto_control is not None and (
                v.match.decision is not MatchDecision.STRONG_MATCH
                or not isinstance(
                    result.request.publication_proof_for(v.job.id, v.job.source),
                    (AshbyPublicationProof, *EMPLOYER_PUBLICATION_PROOF_TYPES),
                )
                or not (v.job.description_text or "").strip()
            ):
                raise RetryableDestinationConflict("static automatic application or description held")
            mandatory_only = False
            if requires_compact_proof(v.job):
                proof = result.request.publication_proof_for(v.job.id, v.job.source)
                if not isinstance(proof, CoreCompactPublicationProof) or not proof.matches_request_match(result.request, v.match):
                    raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: compact scope changed")
                mandatory_only = proof.mandatory_only_verified is not None
                if mandatory_only:
                    from job_scout.domain.models import SearchBrief
                    from job_scout.mandatory_only_match import mandatory_only_match

                    if type(current_brief) is not SearchBrief or not mandatory_only_match(current_brief, v.match):
                        raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: mandatory match changed")
            if v.greenhouse_pair_held:
                raise _OriginalPublicationHeld("prepared posting is no longer fresh at delivery: conflicting exact Greenhouse vacancy identity")
            if v.lifecycle_blocks_publication:
                raise _PostingLifecycleHeld("prepared posting is closed or possibly closed")
            if greenhouse_export_link_held(v.job):
                raise BatchConflict("prepared posting is no longer fresh at delivery: provider URL unbound")
            self._verify_posting_freshness(result.request, v.job, datetime.now(UTC))
            if (
                v.evidence_sha256 != expected[v.job.id]
                or v.historical or self._employer_history_held(c, v.job, batch_id=result.batch_id)
                or v.match.decision
                not in (
                    {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
                    | (
                        {MatchDecision.NEEDS_REVIEW}
                        if result.request.include_needs_review
                        else set()
                    )
                )
                or ((result.request.requires_strong_posting_proof(v.job.source) or requires_staged_employer_proof(v.job))
                    and v.match.decision is not MatchDecision.STRONG_MATCH and not mandatory_only)
                or v.group_id in delivered_groups
            ):
                raise BatchConflict("prepared evidence or delivery state changed")
        return tuple(v.job for v in candidates)

    @staticmethod
    def _require_generation(
        result: DailyBatchResult, expected_generation_id: str | None
    ) -> str:
        generation_id = expected_generation_id or result.generation_id
        if generation_id is None:
            raise BatchConflict("batch generation missing")
        if result.generation_id != generation_id:
            raise BatchConflict("batch revision changed")
        return generation_id

    def fail(
        self,
        batch_id,
        error,
        *,
        expected_generation_id: str | None = None,
        preview: bool = False,
    ):
        with self.repository.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            result = self._load(c, batch_id, preview=preview)
            generation_id = self._require_generation(result, expected_generation_id)
            c.execute(
                "UPDATE daily_batches SET status='failed',error=? WHERE batch_id=? "
                "AND generation_id=? AND status!='delivered'",
                (str(error), batch_id, generation_id),
            )
            return self._load(c, batch_id, preview=preview)

    @staticmethod
    def _providers_allowed(result, rows):
        return all(
            source_publish_allowed(row.get("Job Platform", ""), result.request)
            and not known_duplicate_or_stale_export_link(row.get("Job Link", ""))
            for row in rows
        )

    @staticmethod
    def _clear_unattempted_journal(
        c, batch_id, generation_id, before, after, *, error_to_restore
    ) -> bool:
        """Under the writer lock, undo this invocation's proved unsent journal."""
        return c.execute(
            "UPDATE daily_batches SET export_before_sha256=NULL,export_after_sha256=NULL,error=? "
            "WHERE batch_id=? AND generation_id=? AND status!='delivered' AND error IS NULL "
            "AND export_before_sha256=? AND export_after_sha256=?",
            (error_to_restore, batch_id, generation_id, before, after),
        ).rowcount == 1

    def _fail_before_publish(self, c, batch_id, generation_id, owned_journal, before, after, error):
        from job_scout.strict_release_guard import _scope_errors

        message = f"unsent journal could not be safely cleared: {error}"
        try:
            if (
                owned_journal is None or owned_journal[:2] != (before, after)
                or not self._clear_unattempted_journal(
                    c, batch_id, generation_id, before, after, error_to_restore=owned_journal[2],
                )
            ):
                raise RetryableDestinationConflict(message)
            c.execute(
                "UPDATE daily_batches SET status='failed', error=? "
                "WHERE batch_id=? AND generation_id=?",
                (str(error), batch_id, generation_id),
            )
            return self._load(c, batch_id)
        except _scope_errors(c):
            # No failure-state write outside this transaction when ownership or
            # cleanup cannot be proved. Keep the journal for reconciliation.
            raise RetryableDestinationConflict(message) from None

    def finalize(
        self,
        batch_id,
        plan,
        inspect,
        publish,
        *,
        expected_generation_id: str | None = None,
        reconcile_only: bool = False,
        confirmed_existing_only: bool = False,
        publish_checked=None,
        preview_gate=None,
        after_commit=None,
        expected_profile_control_sha256=None,
        static_auto_control=None,
    ):
        """Journal and deliver only the exact generation that was guarded."""
        if confirmed_existing_only and (not reconcile_only or expected_generation_id is None):
            raise ValueError("confirmed-only recovery requires an exact generation and reconcile-only mode")
        from job_scout.strict_release_guard import _scope_errors, check_locked_scope

        preview = preview_gate is not None
        if static_auto_control is not None and (
            preview or reconcile_only or confirmed_existing_only or publish_checked is None
            or expected_generation_id is None or expected_profile_control_sha256 is not None
        ):
            raise ValueError("static automatic commitment requires a fresh checked registered append")
        if expected_profile_control_sha256 is not None and (preview or reconcile_only or publish_checked is None):
            raise ValueError("automatic control commitment requires a fresh checked append")
        if after_commit is not None and (preview or reconcile_only or not callable(after_commit)):
            raise ValueError("post-commit presentation requires ordinary verified delivery")
        if preview and (confirmed_existing_only or publish_checked is None):
            raise ValueError("Review preview requires its explicit append-time gate")

        def verify_selected(c, result):
            if preview:
                preview_gate.verify(c, result)
                return ()
            return self._verify_selected(c, result,
                **({"expected_profile_control_sha256": expected_profile_control_sha256}
                   if expected_profile_control_sha256 is not None else {}),
                **({"static_auto_control": static_auto_control} if static_auto_control is not None else {}))

        def check_peer(c, result):
            if not preview:
                self._check_peer_uncertain(c, result)

        def verify_window(result):
            if not preview:
                self._verify_observation_window(result)

        generation_id = expected_generation_id
        journal_created = False
        owned_journal = None
        pinned_binding = None
        paired = None
        pre_send_refusal = None
        frozen_rows_witness: list[_FrozenRowsWitness] = []

        def restore_before_send(c, refusal):
            try:
                if (
                    (pinned_binding is not None or paired is not None)
                    and owned_journal is not None
                    and self._clear_unattempted_journal(
                        c, batch_id, generation_id, owned_journal[0], owned_journal[1],
                        error_to_restore=owned_journal[2],
                    )
                ):
                    # Commit only restoration of our exact, newly created journal.
                    c.commit()
            except _scope_errors(c):
                # A failed cleanup must not become a separate failure-state write.
                raise refusal from None

        try:
            with self.repository.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                result = self._load(c, batch_id, preview=preview)
                generation_id = self._require_generation(result, generation_id)
                if result.status == "delivered":
                    return result
                require_paired_registered_sheet(result.request.client_id, result.request.destination)
                paired = paired_delivery_peer(result.request.client_id, result.request.destination)
                if preview:
                    preview_gate.check_binding(c, result)
                elif not confirmed_existing_only:
                    self._assert_ordinary_destination(c, result.request)
                    if result.request.destination.startswith("client-sheet://"):
                        # The publisher resolves the worksheet before this lock.
                        # If a verified rebind won the race before journal creation,
                        # its newer binding must not be bypassed by that old snapshot.
                        registration = c.execute(
                            "SELECT config_sha256,status FROM client_sheet_destinations "
                            "WHERE client_id=? AND destination_id=?",
                            (result.request.client_id, result.request.destination_id),
                        ).fetchone()
                        if (registration is None or registration["status"] != "ready"
                                or registration["config_sha256"] != result.request.destination_config_sha256):
                            raise BatchConflict("client delivery destination changed after batch preparation")
                    pinned_binding = check_locked_scope(
                        c, result.request, batch_id, generation_id=generation_id,
                    )
                pending = c.execute(
                    "SELECT batch_id FROM daily_batches WHERE destination=? AND status!='delivered' "
                    "AND export_after_sha256 IS NOT NULL AND batch_id!=?",
                    (result.request.destination, batch_id),
                ).fetchone()
                if pending:
                    raise BatchConflict("destination has an unresolved batch export")
                journal = c.execute(
                    "SELECT export_after_sha256 FROM daily_batches WHERE batch_id=?", (batch_id,)
                ).fetchone()[0]
                if reconcile_only and journal is None:
                    raise RetryableDestinationConflict("no journaled append to reconcile")
                if journal is None:
                    check_peer(c, result)
                    verify_selected(c, result)
                    rows = self._frozen_rows(c, result, capture=frozen_rows_witness)
                    if static_auto_control is not None and (len(rows)!=1 or not str(rows[0].get("Job Description", "")).strip()):
                        raise RetryableDestinationConflict("static automatic verified description held")
                    if not preview and not self._providers_allowed(result, rows):
                        # There is no external append journal; the existing
                        # stale-unpublished path may safely prepare a new batch.
                        raise BatchConflict(
                            "prepared posting is no longer fresh at delivery: provider publication paused"
                        )
                    before, after = plan(rows)
                    verify_window(result)
                    if pinned_binding is not None:
                        check_locked_scope(
                            c, result.request, batch_id, generation_id=generation_id,
                            pinned_binding=pinned_binding,
                        )
                    c.execute(
                        "UPDATE daily_batches SET export_before_sha256=?, "
                        "export_after_sha256=?, error=NULL WHERE batch_id=?",
                        (before, after, batch_id),
                    )
                    journal_created = True
                    owned_journal = (before, after, result.error)
            with self.repository.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                result = self._load(c, batch_id, preview=preview)
                self._require_generation(result, generation_id)
                if result.status == "delivered":
                    return result
                strict_binding = None
                if preview:
                    try:
                        preview_gate.check_binding(c, result)
                    except RetryableDestinationConflict as refusal:
                        restore_before_send(c, refusal)
                        raise
                elif not confirmed_existing_only:
                    try:
                        self._assert_ordinary_destination(c, result.request)
                        strict_binding = check_locked_scope(
                            c, result.request, batch_id, generation_id=generation_id,
                            pinned_binding=pinned_binding,
                        )
                    except RetryableDestinationConflict as refusal:
                        # The first lock committed our journal, but this lock
                        # has not inspected or sent anything to the Sheet yet.
                        restore_before_send(c, refusal)
                        raise
                row = c.execute(
                    "SELECT export_before_sha256,export_after_sha256 "
                    "FROM daily_batches WHERE batch_id=?",
                    (batch_id,),
                ).fetchone()
                before, after = row["export_before_sha256"], row["export_after_sha256"]
                if confirmed_existing_only:
                    registration = c.execute(
                        "SELECT config_sha256,status FROM client_sheet_destinations "
                        "WHERE client_id=? AND destination_id=?",
                        (result.request.client_id, result.request.destination_id),
                    ).fetchone()
                    if (
                        result.selected_count < 1
                        or registration is None or registration["status"] != "ready"
                        or registration["config_sha256"] != result.request.destination_config_sha256
                        or not all(
                            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                            for value in (before, after)
                        )
                        or before == after
                    ):
                        raise RetryableDestinationConflict("exact existing append is not proved")
                current = inspect()
                rows = self._frozen_rows(
                    c, result, cached=frozen_rows_witness[0] if frozen_rows_witness else None,
                )
                provider_paused = not preview and not self._providers_allowed(result, rows)
                require_original_proof = not preview and result.request.uses_bound_publication_proof
                selected_jobs = ()
                if current != after:
                    if provider_paused:
                        raise RetryableDestinationConflict(
                            "provider publication paused; journaled append is not confirmed"
                        )
                    if reconcile_only:
                        raise RetryableDestinationConflict("journaled append is not confirmed")
                    if current != before:
                        raise BatchConflict(
                            "destination differs from both journal states; reconcile"
                        )
                    if (
                        getattr(result.request, "observation_expires_at", None) is not None
                        or strict_binding is not None
                        or require_original_proof
                        or paired is not None or preview
                    ) and not journal_created:
                        # An unchanged read cannot rule out a delayed Sheets append.
                        # A later invocation can reconcile the after state, but may
                        # never send this scoped batch a second time.
                        message = (
                            "strict Sheet append is uncertain; wait for reconciliation"
                            if strict_binding is not None or require_original_proof else
                            "degraded refresh append is uncertain; reconcile before retry"
                        )
                        raise RetryableDestinationConflict(message)
                    try:
                        check_peer(c, result)
                    except RetryableDestinationConflict as refusal:
                        restore_before_send(c, refusal)
                        raise
                    try:
                        selected_jobs = verify_selected(c, result)
                        verify_window(result)
                    except (
                        _ScopedObservationExpired, _OriginalPublicationHeld, _PostingLifecycleHeld,
                    ) as error:
                        # The scoped journal is new and publish was never called.
                        if not isinstance(error, _ScopedObservationExpired):
                            pre_send_refusal = error
                        return self._fail_before_publish(
                            c, batch_id, generation_id, owned_journal, before, after, error,
                        )
                    except BatchConflict as error:
                        if paired is None:
                            raise
                        refusal = RetryableDestinationConflict(str(error))
                        restore_before_send(c, refusal)
                        raise refusal from None
                pair_guard = (
                    result.request.destination.startswith(("client-sheet://", "gsheet://"))
                    and any(job.source == "greenhouse" for job in selected_jobs)
                )
                mapped_sheet_already_confirmed = current == after and (
                    result.request.destination.startswith("client-sheet://")
                    or (require_original_proof and result.request.destination.startswith("gsheet://"))
                )
                # The exact registered Sheet image proves the prior append. Do
                # not enter another read-and-append path, which could observe a
                # stale pre-image and write a second time. CSV fsync is unchanged.
                if (
                    not mapped_sheet_already_confirmed
                    and not reconcile_only
                    and not provider_paused
                    and (current != after or getattr(result.request, "observation_expires_at", None) is None)
                ):
                    if strict_binding is None and not require_original_proof and paired is None and not preview and not pair_guard and static_auto_control is None:
                        publish(rows, before, after)
                    else:
                        if publish_checked is None:
                            raise RetryableDestinationConflict(
                                "strict delivery requires an append-time evidence check"
                            )

                        def verify_before_append():
                            if paired is not None or preview or static_auto_control is not None:
                                try:
                                    check_peer(c, result)
                                    verify_selected(c, result)
                                except BatchConflict as error:
                                    raise _StrictPreSendHold(str(error)) from None
                            if pair_guard and paired is None and not preview:
                                from job_scout.greenhouse_pair import pair_holds

                                if pair_holds(c, selected_jobs):
                                    raise _OriginalPublicationHeld(
                                        "prepared posting is no longer fresh at delivery: "
                                        "conflicting exact Greenhouse vacancy identity"
                                    )
                            if strict_binding is not None:
                                try:
                                    check_locked_scope(
                                        c, result.request, batch_id, generation_id=generation_id,
                                        pinned_binding=strict_binding,
                                    )
                                except RetryableDestinationConflict as error:
                                    # The publisher invokes this before its write.
                                    raise _StrictPreSendHold(str(error)) from None
                            if require_original_proof:
                                try:
                                    self._verify_managed_publication_scope(c, result.request,
                                        **({"expected_profile_control_sha256": expected_profile_control_sha256}
                                           if expected_profile_control_sha256 is not None else {}))
                                except _OriginalPublicationHeld as refusal:
                                    raise _StrictPreSendHold(str(refusal)) from None
                                if current == after:
                                    raise RetryableDestinationConflict(
                                        "confirmed export changed; reconcile before retry"
                                    )
                                now = datetime.now(UTC)
                                for job in selected_jobs:
                                    self._verify_posting_freshness(result.request, job, now)

                        try:
                            publish_checked(rows, before, after, before_append=verify_before_append)
                        except _StrictPreSendHold as refusal:
                            if owned_journal is not None and owned_journal[:2] == (before, after):
                                restore_before_send(c, refusal)
                            raise
                        except _OriginalPublicationHeld as error:
                            # This callback refused before any write. Only clear
                            # the unsent exact journal owned by this invocation.
                            pre_send_refusal = error
                            return self._fail_before_publish(
                                c, batch_id, generation_id, owned_journal, before, after, error,
                            )
                now = datetime.now(UTC).isoformat()
                if not preview:
                    selected_ids = [
                        item.representative_job_id for item in result.items
                    ]
                    current_groups = self._groups_for_jobs(c, selected_ids)
                    missing_groups = [
                        job_id for job_id in selected_ids if job_id not in current_groups
                    ]
                    if missing_groups:
                        raise BatchConflict(
                            f"posting has no delivery group: {missing_groups[0]}"
                        )
                    c.executemany(
                        "INSERT OR IGNORE INTO group_deliveries VALUES (?,?,?,?,?)",
                        [
                            (
                                current_groups[item.representative_job_id],
                                result.request.client_id,
                                result.request.destination,
                                item.representative_job_id,
                                now,
                            )
                            for item in result.items
                        ],
                    )
                    c.executemany(
                        "INSERT OR IGNORE INTO exports VALUES (?,?,?,?)",
                        [
                            (
                                item.representative_job_id,
                                result.request.client_id,
                                result.request.destination,
                                now,
                            )
                            for item in result.items
                        ],
                    )
                c.execute(
                    "UPDATE daily_batches SET status='delivered',delivered_at=?,error=NULL "
                    "WHERE batch_id=?",
                    (now, batch_id),
                )
                delivered = self._load(c, batch_id, preview=preview)
        except Exception as error:
            if pre_send_refusal is not None:
                if isinstance(error, RetryableDestinationConflict):
                    raise
                # Connection exit may have failed before or after committing.
                # Never follow it with an independent guessed status write.
                gate = ("posting lifecycle" if isinstance(pre_send_refusal, _PostingLifecycleHeld)
                        else "original-publication")
                raise RetryableDestinationConflict(
                    f"{gate} transaction exit is uncertain: {pre_send_refusal}"
                ) from None
            if not isinstance(error, (OSError, sqlite3.Error, ValueError, csv.Error)):
                raise
            if confirmed_existing_only or isinstance(error, RetryableDestinationConflict):
                raise
            if isinstance(error, BatchConflict) and str(error) in {
                "batch not found",
                "batch revision changed",
                "batch generation missing",
            }:
                raise
            return self.fail(
                batch_id, "Review preview append outcome uncertain; reconcile" if preview else error,
                expected_generation_id=generation_id, preview=preview,
            )
        else:
            # Only this invocation made the delivered transition and completed
            # the repository context (including commit). Early already-delivered
            # returns and uncertain commit acknowledgements never invoke this.
            if after_commit is not None:
                try:
                    after_commit(delivered)
                except Exception:  # noqa: BLE001, S110 - presentation failures never affect committed delivery
                    # Optional post-commit presentation cannot change delivery.
                    pass
            return delivered
