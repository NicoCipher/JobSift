"""Persistent state for live ATS source discovery and health-gated admission."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from job_scout.production_registry import ProductionTarget
from job_scout.reviewed_greenhouse_seeds import (
    REVIEWED_GREENHOUSE_DISCOVERY_SOURCE,
    REVIEWED_GREENHOUSE_MAX_AGE,
)
from job_scout.reviewed_workable_seeds import (
    REVIEWED_WORKABLE_BOARDS,
    REVIEWED_WORKABLE_DISCOVERY_SOURCE,
    reviewed_candidate_values,
)
from job_scout.reviewed_workable_seeds import review_is_current as workable_review_is_current
from job_scout.storage.discovery_renewal_budget import (
    RenewalBudgetEvidence,
    validated_evidence,
    verified_first_probe_lane,
)
from job_scout.storage.sqlite import SQLiteRepository

PUBLICATION_GRANT_SOURCE = "publication-grant-v1"
SHARED_INDEX_QUOTA_SOURCE = "shared-index-quota-v1"
MAX_HEALTH_CHECKS = 300
MAX_ADMISSION_HEALTH_AGE_HOURS = 48

SOURCE_DISCOVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_discovery_targets (
  target_identity TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  coordinates_json TEXT NOT NULL,
  company_hint TEXT NOT NULL,
  first_discovered_at TEXT NOT NULL,
  last_discovered_at TEXT NOT NULL,
  last_discovery_source TEXT NOT NULL,
  last_discovery_crawl_id TEXT NOT NULL,
  last_discovery_url TEXT NOT NULL,
  latest_health_classification TEXT,
  latest_health_checked_at TEXT,
  latest_health_evidence_sha256 TEXT,
  health_current_postings INTEGER,
  health_inventory_exact INTEGER
    CHECK(health_inventory_exact IN (0,1) OR health_inventory_exact IS NULL),
  health_error TEXT,
  admitted INTEGER NOT NULL DEFAULT 0 CHECK(admitted IN (0,1)),
  admitted_at TEXT,
  next_health_check_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_source_discovery_targets_health_due
  ON source_discovery_targets(next_health_check_at, latest_health_checked_at);
CREATE INDEX IF NOT EXISTS ix_source_discovery_targets_admitted
  ON source_discovery_targets(admitted, latest_health_checked_at);

CREATE TABLE IF NOT EXISTS source_discovery_evidence (
  evidence_id TEXT PRIMARY KEY,
  target_identity TEXT NOT NULL
    REFERENCES source_discovery_targets(target_identity) ON DELETE CASCADE,
  discovery_source TEXT NOT NULL,
  crawl_id TEXT NOT NULL,
  query_id TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  discovered_url TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  evidence_sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_source_discovery_evidence_target
  ON source_discovery_evidence(target_identity, observed_at);
CREATE INDEX IF NOT EXISTS ix_source_discovery_evidence_retention
  ON source_discovery_evidence(observed_at, target_identity);

CREATE TABLE IF NOT EXISTS source_discovery_health_evidence (
  evidence_id TEXT PRIMARY KEY,
  target_identity TEXT NOT NULL
    REFERENCES source_discovery_targets(target_identity) ON DELETE CASCADE,
  checked_at TEXT NOT NULL,
  classification TEXT NOT NULL,
  current_postings INTEGER,
  inventory_exact INTEGER CHECK(inventory_exact IN (0,1) OR inventory_exact IS NULL),
  http_status INTEGER,
  request_count INTEGER NOT NULL,
  error TEXT,
  evidence_json TEXT NOT NULL,
  evidence_sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_source_discovery_health_target
  ON source_discovery_health_evidence(target_identity, checked_at);
CREATE INDEX IF NOT EXISTS ix_source_discovery_health_retention
  ON source_discovery_health_evidence(checked_at, target_identity);

CREATE TABLE IF NOT EXISTS source_discovery_cursors (
  discovery_source TEXT NOT NULL,
  query_id TEXT NOT NULL,
  crawl_id TEXT NOT NULL,
  page INTEGER NOT NULL CHECK(page >= 0),
  pages INTEGER NOT NULL CHECK(pages >= 1),
  updated_at TEXT NOT NULL,
  PRIMARY KEY(discovery_source, query_id)
);
"""


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _health_interval(classification: str) -> timedelta:
    if classification in {"active", "valid_empty"}:
        return timedelta(hours=24)
    if classification in {"invalid", "unprocessable"}:
        return timedelta(days=7)
    if classification == "restricted":
        return timedelta(days=3)
    return timedelta(hours=6)


def _begin_write(connection) -> None:
    """Serialize discovery writes without holding JobSift's global writer lock."""

    if getattr(connection, "is_postgres", False):
        # Discovery's check-then-insert/update rules need serialization across
        # *all* callers (including ad-hoc CLI), not only the scheduled workflow.
        # This transaction-scoped lock covers only source-discovery writers,
        # so inventory and client delivery can proceed independently.
        connection.execute("BEGIN")
        connection.execute("SELECT pg_advisory_xact_lock(1246971974, 1)")
    else:
        # SQLite provides the same protection with its immediate writer lock.
        connection.execute("BEGIN IMMEDIATE")


@dataclass(frozen=True)
class InventoryHealthRenewal:
    target: ProductionTarget
    prior_checked_at: datetime
    prior_evidence_sha256: str
    observed_at: datetime
    completed_at: datetime
    current_postings: int
    normalized_jobs: int
    shard_artifact_sha256: str
    request_count: int


@dataclass(frozen=True)
class CommittedInventoryHealth:
    run_id: str
    plan_id: str
    started_at: datetime
    persisted_at: datetime
    status: str
    artifact_set_sha256: str


class SourceDiscoveryStore:
    """Auditable candidate, health-evidence, admission and crawl-cursor state."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        with repository.connect() as connection:
            connection.executescript(SOURCE_DISCOVERY_SCHEMA)

    def prune_evidence(
        self,
        *,
        now: datetime | None = None,
        retention_days: int = 30,
    ) -> dict[str, int]:
        """Bound discovery history while preserving the latest evidence per target.

        The target table is the operational source of truth for current discovery
        and health state. Evidence older than the retention window is therefore
        removable only when a newer record for the same target exists.
        """
        if retention_days < 1:
            raise ValueError("evidence retention must be at least one day")
        cutoff = (_aware(now or datetime.now(UTC)) - timedelta(days=retention_days)).isoformat()
        counts = {"deleted_discovery_evidence": 0, "deleted_health_evidence": 0}
        with self.repository.connect() as connection:
            _begin_write(connection)
            counts["deleted_discovery_evidence"] = connection.execute(
                "DELETE FROM source_discovery_evidence AS old "
                "WHERE old.observed_at < ? AND EXISTS ("
                "SELECT 1 FROM source_discovery_evidence AS newer "
                "WHERE newer.target_identity=old.target_identity "
                "AND (newer.observed_at>old.observed_at OR "
                "(newer.observed_at=old.observed_at AND newer.evidence_id>old.evidence_id))"
                ")",
                (cutoff,),
            ).rowcount
            counts["deleted_health_evidence"] = connection.execute(
                "DELETE FROM source_discovery_health_evidence AS old "
                "WHERE old.checked_at < ? AND NOT EXISTS ("
                "SELECT 1 FROM source_discovery_targets AS target "
                "WHERE target.target_identity=old.target_identity "
                "AND target.latest_health_evidence_sha256=old.evidence_sha256"
                ") AND EXISTS ("
                "SELECT 1 FROM source_discovery_health_evidence AS newer "
                "WHERE newer.target_identity=old.target_identity "
                "AND (newer.checked_at>old.checked_at OR "
                "(newer.checked_at=old.checked_at AND newer.evidence_id>old.evidence_id))"
                ")",
                (cutoff,),
            ).rowcount
        return counts

    def prune_inactive_targets(
        self,
        *,
        now: datetime | None = None,
        retention_days: int = 30,
        batch_size: int = 250,
    ) -> dict[str, int]:
        """Expire stale candidates that have never passed health-gated admission.

        Admitted targets and recently discovered/rechecked candidates are never
        eligible. Deleting a target cascades only its own discovery evidence;
        provider identity and client-delivery ledgers are unrelated and untouched.
        Bounded batches limit lock duration and write amplification.
        """
        if retention_days < 1:
            raise ValueError("target retention must be at least one day")
        if batch_size < 1:
            raise ValueError("target retention batch size must be positive")

        current_dt = _aware(now or datetime.now(UTC))
        current = current_dt.isoformat()
        cutoff = (current_dt - timedelta(days=retention_days)).isoformat()
        deleted = 0

        with self.repository.connect() as connection:
            while True:
                _begin_write(connection)
                removed = connection.execute(
                    "DELETE FROM source_discovery_targets "
                    "WHERE target_identity IN ("
                    "SELECT target_identity FROM source_discovery_targets "
                    "WHERE admitted=0 AND admitted_at IS NULL "
                    "AND last_discovered_at<? "
                    "AND (latest_health_checked_at IS NULL "
                    "OR latest_health_checked_at<?) "
                    "AND (next_health_check_at IS NULL OR next_health_check_at<=?) "
                    "ORDER BY last_discovered_at,target_identity LIMIT ?"
                    ")",
                    (cutoff, cutoff, current, batch_size),
                ).rowcount
                deleted += max(removed, 0)
                connection.commit()
                if removed <= 0:
                    break

        return {
            "deleted_inactive_never_admitted_targets": deleted,
            "retention_days": retention_days,
            "batch_size": batch_size,
        }

    def get_cursor(self, *, discovery_source: str, query_id: str) -> dict[str, Any] | None:
        with self.repository.connect() as connection:
            row = connection.execute(
                "SELECT crawl_id,page,pages,updated_at FROM source_discovery_cursors "
                "WHERE discovery_source=? AND query_id=?",
                (discovery_source, query_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "crawl_id": row["crawl_id"],
            "page": row["page"],
            "pages": row["pages"],
            "updated_at": row["updated_at"],
        }

    def claim_publication_grant(
        self, *, grant_id: str, policy_sha256: str, expires_at: datetime,
        max_requests: int, now: datetime,
    ) -> bool:
        """Charge the whole explicit grant once, never refund on an uncertain exit."""
        identity = UUID(grant_id)
        if (
            str(identity) != grant_id or identity.version != 4
            or not re.fullmatch(r"[0-9a-f]{64}", policy_sha256)
            or now.utcoffset() is None or expires_at.utcoffset() is None
            or not now < expires_at <= now + timedelta(hours=6)
            or type(max_requests) is not int or not 2 <= max_requests <= 15
        ):
            raise ValueError("invalid publication reservation")
        with self.repository.connect() as connection:
            if self.repository.remote_url and not getattr(connection, "is_postgres", False):
                # A replicated local file cannot prove one claim across hosts.
                raise ValueError("publication reservation requires authoritative storage")
            _begin_write(connection)
            result = connection.execute(
                "INSERT INTO source_discovery_cursors "
                "(discovery_source,query_id,crawl_id,page,pages,updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(discovery_source,query_id) DO NOTHING",
                (PUBLICATION_GRANT_SOURCE, grant_id, _canonical({
                    "policy_sha256": policy_sha256, "expires_at": _aware(expires_at).isoformat(),
                    "reserved_requests": max_requests,
                }), 0, 1, _aware(now).isoformat()),
            )
            won = result.rowcount == 1
        return won

    def set_cursor(
        self,
        *,
        discovery_source: str,
        query_id: str,
        crawl_id: str,
        page: int,
        pages: int,
        updated_at: datetime,
    ) -> None:
        if discovery_source == PUBLICATION_GRANT_SOURCE:
            raise ValueError("publication grant reservations are immutable")
        if discovery_source == SHARED_INDEX_QUOTA_SOURCE:
            raise ValueError("shared index quota requires its atomic writer")
        if page < 0 or pages < 1 or page >= pages:
            raise ValueError("invalid source-discovery cursor")
        with self.repository.connect() as connection:
            _begin_write(connection)
            connection.execute(
                "INSERT INTO source_discovery_cursors "
                "(discovery_source,query_id,crawl_id,page,pages,updated_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
                "crawl_id=excluded.crawl_id,page=excluded.page,pages=excluded.pages,"
                "updated_at=excluded.updated_at",
                (
                    discovery_source,
                    query_id,
                    crawl_id,
                    page,
                    pages,
                    _aware(updated_at).isoformat(),
                ),
            )

    @staticmethod
    def _observe_one(
        connection, value: dict[str, Any], *, new_targets_only: bool = False
    ) -> tuple[bool, bool]:
        observed = _aware(value["observed_at"]).isoformat()
        coordinates = value["coordinates"]
        coordinates_json = _canonical(coordinates)
        target_identity = value["target_identity"]
        source = value["source"]
        evidence_payload = {
            "target_identity": target_identity,
            "source": source,
            "coordinates": coordinates,
            "discovery_source": value["discovery_source"],
            "crawl_id": value["crawl_id"],
            "query_id": value["query_id"],
            "captured_at": value["captured_at"],
            "discovered_url": value["discovered_url"],
        }
        evidence_sha = _digest(evidence_payload)

        existing = connection.execute(
            "SELECT source,coordinates_json FROM source_discovery_targets "
            "WHERE target_identity=?",
            (target_identity,),
        ).fetchone()
        if existing is not None and (
            existing["source"] != source
            or existing["coordinates_json"] != coordinates_json
        ):
            raise ValueError("discovered target identity changed source coordinates")
        if existing is not None and new_targets_only:
            return False, False

        inserted_target = (
            connection.execute(
                "INSERT OR IGNORE INTO source_discovery_targets "
                "(target_identity,source,coordinates_json,company_hint,"
                "first_discovered_at,last_discovered_at,last_discovery_source,"
                "last_discovery_crawl_id,last_discovery_url) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    target_identity,
                    source,
                    coordinates_json,
                    value["company_hint"],
                    observed,
                    observed,
                    value["discovery_source"],
                    value["crawl_id"],
                    value["discovered_url"],
                ),
            ).rowcount
            == 1
        )
        if not inserted_target:
            if new_targets_only:
                return False, False
            connection.execute(
                "UPDATE source_discovery_targets SET "
                "last_discovered_at=?,last_discovery_source=?,"
                "last_discovery_crawl_id=?,last_discovery_url=? "
                "WHERE target_identity=?",
                (
                    observed,
                    value["discovery_source"],
                    value["crawl_id"],
                    value["discovered_url"],
                    target_identity,
                ),
            )

        inserted_evidence = (
            connection.execute(
                "INSERT OR IGNORE INTO source_discovery_evidence "
                "(evidence_id,target_identity,discovery_source,crawl_id,query_id,"
                "captured_at,discovered_url,observed_at,evidence_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    evidence_sha,
                    target_identity,
                    value["discovery_source"],
                    value["crawl_id"],
                    value["query_id"],
                    value["captured_at"],
                    value["discovered_url"],
                    observed,
                    evidence_sha,
                ),
            ).rowcount
            == 1
        )
        return inserted_target, inserted_evidence

    def observe_candidates(
        self,
        values: list[dict[str, Any]],
        *,
        check_runtime: Callable[[], None] | None = None,
    ) -> tuple[int, int]:
        """Persist one complete discovery page, or roll it back on a local deadline."""
        if check_runtime is not None:
            check_runtime()
        if not values:
            return 0, 0
        inserted_targets = 0
        inserted_evidence = 0
        with self.repository.connect() as connection:
            _begin_write(connection)
            for value in values:
                if check_runtime is not None:
                    check_runtime()
                target_added, evidence_added = self._observe_one(connection, value)
                inserted_targets += int(target_added)
                inserted_evidence += int(evidence_added)
            # The callback must raise out of the transaction, never be caught
            # here. Prior committed pages survive; this one must not advance.
            if check_runtime is not None:
                check_runtime()
        return inserted_targets, inserted_evidence

    def observe_reviewed_greenhouse_candidates(
        self, values: list[dict[str, Any]]
    ) -> tuple[int, int]:
        """Atomically insert only new reviewed routes and count case-alias holds."""
        if any(
            value["source"] != "greenhouse"
            or value["discovery_source"] != REVIEWED_GREENHOUSE_DISCOVERY_SOURCE
            for value in values
        ):
            raise ValueError("reviewed Greenhouse queue requires reviewed source evidence")
        return self._observe_new_reviewed_candidates(values)

    def observe_reviewed_workable_candidates(
        self, values: list[dict[str, Any]]
    ) -> tuple[int, int]:
        """Reuse the insert-only reviewed queue for only the four exact board witnesses."""
        expected = {
            value["target_identity"]: value for value in reviewed_candidate_values()
        }
        seen = set()
        for value in values:
            identity = value.get("target_identity")
            if identity in seen or value != expected.get(identity):
                raise ValueError("reviewed Workable queue requires the exact public board witness")
            seen.add(identity)
        return self._observe_new_reviewed_candidates(values)

    def _observe_new_reviewed_candidates(
        self, values: list[dict[str, Any]]
    ) -> tuple[int, int]:
        if not values:
            return 0, 0
        added = held = 0
        with self.repository.connect() as connection:
            _begin_write(connection)
            for value in values:
                identity = value["target_identity"]
                alias = connection.execute(
                    "SELECT 1 FROM source_discovery_targets WHERE "
                    "LOWER(target_identity)=? AND target_identity<>? LIMIT 1",
                    (identity.lower(), identity),
                ).fetchone()
                if alias is not None:
                    held += 1
                    continue
                target_added, _ = self._observe_one(connection, value, new_targets_only=True)
                added += int(target_added)
        return added, held

    def observe_candidate(
        self,
        *,
        target_identity: str,
        source: str,
        coordinates: dict[str, str],
        company_hint: str,
        discovery_source: str,
        crawl_id: str,
        query_id: str,
        captured_at: str,
        discovered_url: str,
        observed_at: datetime,
    ) -> tuple[bool, bool]:
        return tuple(
            bool(value)
            for value in self.observe_candidates(
                [
                    {
                        "target_identity": target_identity,
                        "source": source,
                        "coordinates": coordinates,
                        "company_hint": company_hint,
                        "discovery_source": discovery_source,
                        "crawl_id": crawl_id,
                        "query_id": query_id,
                        "captured_at": captured_at,
                        "discovered_url": discovered_url,
                        "observed_at": observed_at,
                    }
                ]
            )
        )

    def health_candidates(
        self,
        *,
        now: datetime,
        limit: int,
        admission_max_age_hours: int = 48,
        expiry_guard_hours: int = 6,
        reviewed_authority_as_of: datetime | None = None,
        reviewed_baseline_matches: set[str] | None = None,
        renewal_budget: RenewalBudgetEvidence | None = None,
        rotate_saturated_ordinary: bool = False,
        interleave_runtime_first_probes: bool = False,
    ) -> list[dict[str, Any]]:
        """Select due checks, allowing a bounded ordinary first-probe share.

        At full expiry-guard saturation, ordinary selection may defer up to
        one twentieth of urgent work (one at limits >=3) to permit first
        probes. Deferred boards may expire; admission still requires current
        active evidence. The verified renewal-proof path is unchanged.
        Outside saturation, the existing reserve and spare-capacity rules apply.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_HEALTH_CHECKS:
            raise ValueError(f"health candidate limit must be between 1 and {MAX_HEALTH_CHECKS}")
        if (type(admission_max_age_hours) is not int
                or not 1 <= admission_max_age_hours <= MAX_ADMISSION_HEALTH_AGE_HOURS):
            raise ValueError(f"admission health age must be between 1 and {MAX_ADMISSION_HEALTH_AGE_HOURS} hours")
        if expiry_guard_hours < 0:
            raise ValueError("health expiry guard cannot be negative")

        effective_guard_hours = min(
            expiry_guard_hours,
            max(admission_max_age_hours - 1, 0),
        )
        current_dt = _aware(now)
        current = current_dt.isoformat()
        urgent_cutoff = (
            current_dt
            - timedelta(hours=admission_max_age_hours - effective_guard_hours)
        ).isoformat()
        select_columns = (
            "SELECT target_identity,source,coordinates_json,company_hint,"
            "latest_health_classification,latest_health_checked_at,"
            "admitted,admitted_at,first_discovered_at,next_health_check_at,last_discovery_source "
            "FROM source_discovery_targets "
        )
        due_clause = (
            "WHERE (next_health_check_at IS NULL OR next_health_check_at<=?) "
        )
        # A reviewed-only row has never gained independent discovery authority:
        # reviewed intake is insert-only, while normal discovery replaces the
        # last source. Hold only its first probe; checked rows keep normal policy.
        reviewed_cutoff = (
            _aware(reviewed_authority_as_of or current_dt) - REVIEWED_GREENHOUSE_MAX_AGE
        ).isoformat()
        baseline_matches = sorted(reviewed_baseline_matches or ())
        baseline_hold = (
            "AND target_identity NOT IN (" + ",".join("?" for _ in baseline_matches) + ") "
            if baseline_matches else ""
        )
        reviewed_eligibility = (
            "AND (last_discovery_source IS NULL OR last_discovery_source NOT IN (?,?) OR (first_discovered_at>? "
            "AND NOT EXISTS (SELECT 1 FROM source_discovery_targets AS case_alias "
            "WHERE LOWER(case_alias.target_identity)=LOWER(source_discovery_targets.target_identity) "
            "AND case_alias.target_identity<>source_discovery_targets.target_identity) "
            + baseline_hold + ")) "
        )
        # A failed Workable probe proves neither admission nor renewed review
        # authority. Never-admitted reviewed-only rows may retry only while
        # their original public review is current. Established admitted rows
        # and independently discovered rows retain the existing routine lane.
        workable_routine_eligibility = (
            "AND (last_discovery_source IS NULL OR last_discovery_source<>? "
            "OR admitted=1 OR admitted_at IS NOT NULL OR (first_discovered_at>? "
            "AND NOT EXISTS (SELECT 1 FROM source_discovery_targets AS case_alias "
            "WHERE LOWER(case_alias.target_identity)=LOWER(source_discovery_targets.target_identity) "
            "AND case_alias.target_identity<>source_discovery_targets.target_identity) "
            + baseline_hold + ")) "
        )
        budget = validated_evidence(
            renewal_budget,
            current=current_dt,
            limit=limit,
            admission_max_age_hours=admission_max_age_hours,
            expiry_guard_hours=expiry_guard_hours,
        )
        with self.repository.connect() as connection:
            if budget is not None:
                # All candidate queues and active proof must be one DB view.
                if getattr(connection, "is_postgres", False):
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                else:
                    connection.execute("BEGIN")
            urgent = connection.execute(
                select_columns
                + due_clause
                + "AND (admitted=1 OR admitted_at IS NOT NULL) "
                "AND latest_health_classification='active' "
                "AND latest_health_checked_at IS NOT NULL "
                "AND latest_health_checked_at<=? "
                "ORDER BY latest_health_checked_at,target_identity LIMIT ?",
                (current, urgent_cutoff, limit),
            ).fetchall()
            # Full ordinary saturation may read a small first-probe lane.
            # Proof-enabled selection retains the existing full lookahead.
            remaining_after_urgent = max(0, limit - len(urgent))
            rotation_slots = (
                max(1, limit // 20)
                if (rotate_saturated_ordinary is True and renewal_budget is None
                    and budget is None and remaining_after_urgent == 0 and limit >= 3)
                else 0
            )
            unchecked_limit = (
                limit if budget is not None else max(remaining_after_urgent, rotation_slots)
            )
            # The four reviewed public Workable identities have a finite
            # first-probe opportunity. Give them a turn inside the existing
            # ordinary unchecked allocation; do not take renewal slots or
            # prioritize routine retries, stale evidence, aliases or other boards.
            unchecked_order = "ORDER BY first_discovered_at,target_identity LIMIT ?"
            unchecked_order_params: tuple[Any, ...] = ()
            if (
                rotate_saturated_ordinary is True
                and interleave_runtime_first_probes is True
                and renewal_budget is None
                and budget is None
                and workable_review_is_current(reviewed_authority_as_of or current_dt)
            ):
                reviewed_ids = tuple(f"workable:{board}" for board in REVIEWED_WORKABLE_BOARDS)
                unchecked_order = (
                    "ORDER BY CASE WHEN last_discovery_source=? AND source='workable' "
                    "AND target_identity IN (" + ",".join("?" for _ in reviewed_ids)
                    + ") THEN 0 ELSE 1 END,first_discovered_at,target_identity LIMIT ?"
                )
                unchecked_order_params = (REVIEWED_WORKABLE_DISCOVERY_SOURCE, *reviewed_ids)
            unchecked = connection.execute(
                select_columns
                + due_clause
                + "AND latest_health_checked_at IS NULL "
                + reviewed_eligibility
                + unchecked_order,
                (current, REVIEWED_GREENHOUSE_DISCOVERY_SOURCE, REVIEWED_WORKABLE_DISCOVERY_SOURCE, reviewed_cutoff,
                 *baseline_matches, *unchecked_order_params, unchecked_limit),
            ).fetchall() if unchecked_limit else []
            reserved_unchecked = min(remaining_after_urgent, limit // 2, len(unchecked))
            routine_limit = limit if budget is not None else remaining_after_urgent - reserved_unchecked
            routine = connection.execute(
                select_columns
                + due_clause
                + "AND latest_health_checked_at IS NOT NULL "
                "AND NOT ("
                "(admitted=1 OR admitted_at IS NOT NULL) "
                "AND latest_health_classification='active' "
                "AND latest_health_checked_at<=?"
                ") "
                + workable_routine_eligibility
                + "ORDER BY "
                "CASE WHEN admitted=1 OR admitted_at IS NOT NULL THEN 0 ELSE 1 END,"
                "COALESCE(next_health_check_at,''),target_identity LIMIT ?",
                (current, urgent_cutoff, REVIEWED_WORKABLE_DISCOVERY_SOURCE, reviewed_cutoff,
                 *baseline_matches, routine_limit),
            ).fetchall() if routine_limit else []
            if budget is not None:
                previously_active = connection.execute(
                    "SELECT target_identity,latest_health_checked_at,"
                    "latest_health_evidence_sha256 FROM source_discovery_targets WHERE "
                    "(admitted=1 OR admitted_at IS NOT NULL) "
                    "AND latest_health_classification='active'"
                ).fetchall()

        selected: list[tuple[Any, str]] = [
            (row, "expiry_guard")
            for row in urgent[:limit - min(rotation_slots, len(unchecked))]
        ]
        remaining = limit - len(selected)
        reserve = min(remaining, limit // 2, len(unchecked))
        selected.extend((row, "new_candidate") for row in unchecked[:reserve])
        remaining = limit - len(selected)

        if remaining:
            selected.extend((row, "routine") for row in routine[:remaining])
            remaining = limit - len(selected)
        if remaining:
            selected.extend(
                (row, "new_candidate")
                for row in unchecked[reserve : reserve + remaining]
            )

        if interleave_runtime_first_probes is True and rotation_slots and reserve:
            # The ordinary first-probe share is already bounded to about 5%.
            # Spread those same selected rows through the urgent queue so a
            # runtime-limited prefix cannot systematically miss the entire share.
            urgent_lane = selected[:limit - reserve]
            first_probe_lane = selected[limit - reserve:]
            selected = []
            cursor = 0
            first_after = min(9, len(urgent_lane) // 2)
            for index, probe in enumerate(first_probe_lane):
                stop = min(len(urgent_lane), first_after + index * 19)
                selected.extend(urgent_lane[cursor:stop])
                selected.append(probe)
                cursor = stop
            selected.extend(urgent_lane[cursor:])

        if budget is not None:
            selected = verified_first_probe_lane(
                selected,
                unchecked,
                previously_active,
                proof=budget,
                limit=limit,
                now=current_dt,
            )

        return [
            {
                "target_identity": row["target_identity"],
                "source": row["source"],
                "coordinates": json.loads(row["coordinates_json"]),
                "company_hint": row["company_hint"],
                "latest_health_classification": row["latest_health_classification"],
                "latest_health_checked_at": row["latest_health_checked_at"],
                "ever_admitted": row["admitted_at"] is not None,
                "health_selection_reason": reason,
                **(
                    {"reviewed_first_discovered_at": row["first_discovered_at"]}
                    if (
                        row["last_discovery_source"] == REVIEWED_GREENHOUSE_DISCOVERY_SOURCE
                        and row["latest_health_checked_at"] is None
                        or row["last_discovery_source"] == REVIEWED_WORKABLE_DISCOVERY_SOURCE
                        and not row["admitted"] and row["admitted_at"] is None
                    )
                    else {}
                ),
            }
            for row, reason in selected
        ]

    @staticmethod
    def _insert_health_evidence(
        connection, *, target_identity: str, checked: datetime, result: dict[str, Any],
    ) -> str:
        evidence_payload = {
            "target_identity": target_identity,
            "checked_at": checked.isoformat(),
            **result,
        }
        evidence_json = _canonical(evidence_payload)
        evidence_sha = hashlib.sha256(evidence_json.encode()).hexdigest()

        connection.execute(
            "INSERT OR IGNORE INTO source_discovery_health_evidence "
            "(evidence_id,target_identity,checked_at,classification,current_postings,"
            "inventory_exact,http_status,request_count,error,evidence_json,evidence_sha256) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                evidence_sha,
                target_identity,
                checked.isoformat(),
                str(result["classification"]),
                result.get("current_postings"),
                (
                    None
                    if result.get("inventory_exact") is None
                    else int(bool(result["inventory_exact"]))
                ),
                result.get("http_status"),
                int(result.get("request_count") or 0),
                result.get("error"),
                evidence_json,
                evidence_sha,
            ),
        )
        return evidence_sha

    @staticmethod
    def _record_health_one(
        connection,
        *,
        target_identity: str,
        checked_at: datetime,
        result: dict[str, Any],
        initial_state: tuple[bool, str | None, bool] | None,
        locked_current=None,
    ) -> tuple[bool, str | None, bool]:
        checked = _aware(checked_at)
        # An already-locked matching row is reusable by the inventory
        # renewal path. Ordinary discovery still performs its existing read.
        current = locked_current
        if current is None:
            current = connection.execute(
                "SELECT latest_health_checked_at,latest_health_evidence_sha256,admitted,admitted_at "
                "FROM source_discovery_targets WHERE target_identity=?",
                (target_identity,),
            ).fetchone()
        if current is None:
            raise ValueError("cannot health-check an unknown discovered target")

        was_admitted = bool(current["admitted"])
        before, initial_admitted_at, _ = (
            initial_state if initial_state is not None
            else (was_admitted, current["admitted_at"], was_admitted)
        )
        evidence_sha = SourceDiscoveryStore._insert_health_evidence(
            connection, target_identity=target_identity, checked=checked, result=result,
        )
        # The writer lock serializes commits, not the preceding HTTP calls.
        # Keep historical evidence, but never let an older observation
        # replace a newer admission decision or postpone its next check.
        if current["latest_health_checked_at"] is not None:
            previous = _aware(datetime.fromisoformat(current["latest_health_checked_at"]))
            if checked < previous:
                return before, initial_admitted_at, was_admitted
            if checked == previous:
                if current["latest_health_evidence_sha256"] == evidence_sha:
                    return before, initial_admitted_at, was_admitted
                # Conflicting observations at the same instant have no
                # authoritative ordering. Keep both facts and a deterministic
                # zero-request local hold until a strictly later probe.
                result = {
                    "classification": "transient_failure",
                    "current_postings": None,
                    "inventory_exact": None,
                    "http_status": None,
                    "request_count": 0,
                    "error": "conflicting health observations at same check time",
                }
                evidence_sha = SourceDiscoveryStore._insert_health_evidence(
                    connection, target_identity=target_identity, checked=checked, result=result,
                )
        classification = str(result["classification"])
        admitted = classification == "active"
        next_check = checked + _health_interval(classification)

        connection.execute(
            "UPDATE source_discovery_targets SET "
            "latest_health_classification=?,latest_health_checked_at=?,"
            "latest_health_evidence_sha256=?,health_current_postings=?,"
            "health_inventory_exact=?,health_error=?,"
            "admitted=?,admitted_at=?,next_health_check_at=? "
            "WHERE target_identity=?",
            (
                classification,
                checked.isoformat(),
                evidence_sha,
                result.get("current_postings"),
                (
                    None
                    if result.get("inventory_exact") is None
                    else int(bool(result.get("inventory_exact")))
                ),
                result.get("error"),
                int(admitted),
                (
                    checked.isoformat() if admitted and initial_admitted_at is None
                    else initial_admitted_at
                ),
                next_check.isoformat(),
                target_identity,
            ),
        )
        return before, initial_admitted_at, admitted

    @classmethod
    def renew_committed_inventory_health(
        cls, repository, *, receipt: CommittedInventoryHealth,
        witnesses: list[InventoryHealthRenewal], now: datetime,
    ) -> dict[str, int]:
        """Reuse committed ordinary inventory evidence only for known due boards.

        Recheck the exact plan's prior evidence under the existing discovery
        writer lock. A newer decision, expired-at-observation record, or
        unknown identity is never replaced. No new discovery request or schema.
        """
        renewed = {"ashby": 0, "smartrecruiters": 0, "greenhouse": 0}
        if not witnesses:
            return renewed
        if len(witnesses) > MAX_HEALTH_CHECKS or len({
            w.target.target_identity for w in witnesses
        }) != len(witnesses):
            raise ValueError("invalid bounded inventory health renewal batch")
        if (
            receipt.status not in {"success", "partial"}
            or receipt.started_at.tzinfo is None or receipt.persisted_at.tzinfo is None
            or now.tzinfo is None or not receipt.started_at <= receipt.persisted_at <= now
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.artifact_set_sha256)
        ):
            raise ValueError("invalid committed inventory health receipt")
        eligible = []
        for w in witnesses:
            if (
                w.target.source not in renewed
                or w.prior_checked_at.tzinfo is None or w.observed_at.tzinfo is None
                or w.completed_at.tzinfo is None
                or not re.fullmatch(r"[0-9a-f]{64}", w.prior_evidence_sha256)
                or not re.fullmatch(r"[0-9a-f]{64}", w.shard_artifact_sha256)
                or type(w.current_postings) is not int or w.current_postings <= 0
                or type(w.normalized_jobs) is not int
                or not 0 <= w.normalized_jobs <= w.current_postings
                or type(w.request_count) is not int
                or (w.target.source == "ashby" and (
                    w.normalized_jobs == 0 or w.request_count != 1
                ))
                or (w.target.source == "smartrecruiters" and not 1 <= w.request_count <= 50)
                or (w.target.source == "greenhouse" and (
                    w.normalized_jobs != 0 or w.request_count != 1
                ))
                or not receipt.started_at <= w.observed_at <= w.completed_at <= receipt.persisted_at
                or not timedelta(hours=24) <= w.observed_at - w.prior_checked_at < timedelta(hours=48)
                or not timedelta(0) <= now - w.observed_at < timedelta(hours=48)
            ):
                continue
            eligible.append(w)
        if not eligible:
            return renewed
        with repository.connect() as connection:
            _begin_write(connection)
            persisted = connection.execute(
                "SELECT plan_id,started_at,completed_at,status FROM inventory_runs WHERE run_id=?",
                (receipt.run_id,),
            ).fetchone()
            if (
                persisted is None or persisted["plan_id"] != receipt.plan_id
                or persisted["status"] != receipt.status or persisted["completed_at"] is None
                or _aware(datetime.fromisoformat(persisted["started_at"])) != receipt.started_at
                or _aware(datetime.fromisoformat(persisted["completed_at"])) != receipt.persisted_at
            ):
                return renewed
            identities = [w.target.target_identity for w in eligible]
            placeholders = ",".join("?" for _ in identities)
            rows = {
                row["target_identity"]: row for row in connection.execute(
                    "SELECT t.target_identity,t.source,t.coordinates_json,t.company_hint,"
                    "t.latest_health_classification,t.latest_health_checked_at,"
                    "t.latest_health_evidence_sha256,t.admitted,t.admitted_at,"
                    "o.source AS observation_source,o.status AS observation_status,"
                    "o.started_at AS observation_started_at,o.completed_at AS observation_completed_at,"
                    "o.raw_postings_received AS observation_raw,o.normalized_jobs AS observation_normalized "
                    "FROM source_discovery_targets t JOIN inventory_target_observations o "
                    "ON o.target_identity=t.target_identity AND o.run_id=? "
                    f"WHERE t.target_identity IN ({placeholders}) AND NOT EXISTS ("
                    "SELECT 1 FROM source_discovery_targets AS alias "
                    "WHERE alias.source=t.source AND alias.admitted=1 "
                    "AND alias.latest_health_classification='active' "
                    "AND LOWER(alias.target_identity)=LOWER(t.target_identity) "
                    "AND alias.target_identity<>t.target_identity)",
                    (receipt.run_id, *identities),
                ).fetchall()
            }
            for w in eligible:
                current = rows.get(w.target.target_identity)
                if (
                    current is None or current["source"] != w.target.source
                    or not current["admitted"] or not current["admitted_at"]
                    or current["latest_health_classification"] != "active"
                    or current["latest_health_evidence_sha256"] != w.prior_evidence_sha256
                    or current["latest_health_checked_at"] is None
                    or _aware(datetime.fromisoformat(current["latest_health_checked_at"]))
                    != w.prior_checked_at
                    or _aware(datetime.fromisoformat(current["admitted_at"])) > w.observed_at
                    or json.loads(current["coordinates_json"]) != w.target.coordinates
                    or current["company_hint"] != w.target.company_hint
                    or current["observation_source"] != w.target.source
                    or current["observation_status"] != "success"
                    or _aware(datetime.fromisoformat(current["observation_started_at"])) != w.observed_at
                    or _aware(datetime.fromisoformat(current["observation_completed_at"])) != w.completed_at
                    or current["observation_raw"] != w.current_postings
                    or current["observation_normalized"] != w.normalized_jobs
                ):
                    continue
                cls._record_health_one(
                    connection, target_identity=w.target.target_identity,
                    checked_at=w.observed_at, initial_state=None, locked_current=current,
                    result={
                        "classification": "active", "current_postings": w.current_postings,
                        "inventory_exact": True, "http_status": 200, "request_count": w.request_count,
                        "error": None, "origin": "committed_inventory",
                        "inventory_run_id": receipt.run_id,
                        "artifact_set_sha256": receipt.artifact_set_sha256,
                        "shard_artifact_sha256": w.shard_artifact_sha256,
                        "prior_health_evidence_sha256": w.prior_evidence_sha256,
                    },
                )
                renewed[w.target.source] += 1
        return renewed

    def record_health_batch(
        self,
        values: list[tuple[str, datetime, dict[str, Any]]],
    ) -> list[tuple[str, str]]:
        """Persist a bounded batch and report only committed admission transitions."""
        states: dict[str, tuple[bool, str | None, bool]] = {}
        if not values:
            return []
        with self.repository.connect() as connection:
            _begin_write(connection)
            for target_identity, checked_at, result in values:
                # Preserve the first committed admission timestamp until the
                # batch commits. An intermediate active state that ends held
                # was never admitted and cannot create historical admission.
                states[target_identity] = self._record_health_one(
                    connection,
                    target_identity=target_identity,
                    checked_at=checked_at,
                    result=result,
                    initial_state=states.get(target_identity),
                )
        return [
            (identity, "reactivated" if initial is not None else "newly_admitted")
            for identity, (before, initial, after) in states.items()
            if not before and after
        ]

    def record_health(
        self,
        *,
        target_identity: str,
        checked_at: datetime,
        result: dict[str, Any],
    ) -> None:
        self.record_health_batch([(target_identity, checked_at, result)])

    def admitted_snapshot(
        self,
        *,
        now: datetime,
        max_health_age_hours: int = 48,
    ) -> tuple[list[ProductionTarget], list[dict[str, Any]]]:
        if (type(max_health_age_hours) is not int
                or not 1 <= max_health_age_hours <= MAX_ADMISSION_HEALTH_AGE_HOURS):
            raise ValueError(f"admission health age must be between 1 and {MAX_ADMISSION_HEALTH_AGE_HOURS} hours")
        cutoff = (_aware(now) - timedelta(hours=max_health_age_hours)).isoformat()
        with self.repository.connect() as connection:
            rows = connection.execute(
                "SELECT target_identity,source,coordinates_json,company_hint,"
                "health_current_postings,health_inventory_exact,"
                "latest_health_checked_at,latest_health_evidence_sha256 "
                "FROM source_discovery_targets "
                "WHERE admitted=1 AND latest_health_classification='active' "
                "AND latest_health_checked_at>=? ORDER BY target_identity",
                (cutoff,),
            ).fetchall()
        targets = [
            ProductionTarget(
                target_identity=row["target_identity"],
                source=row["source"],
                coordinates=json.loads(row["coordinates_json"]),
                company_hint=row["company_hint"],
                health_current_postings=row["health_current_postings"],
                health_inventory_exact=(
                    None
                    if row["health_inventory_exact"] is None
                    else bool(row["health_inventory_exact"])
                ),
            )
            for row in rows
        ]
        evidence = [
            {
                "target_identity": row["target_identity"],
                "health_checked_at": row["latest_health_checked_at"],
                "health_evidence_sha256": row["latest_health_evidence_sha256"],
            }
            for row in rows
        ]
        if any(
            not value["health_evidence_sha256"]
            for value in evidence
        ):
            raise ValueError("admitted target is missing authoritative health evidence")
        return targets, evidence

    def admitted_targets(
        self,
        *,
        now: datetime,
        max_health_age_hours: int = 48,
    ) -> list[ProductionTarget]:
        targets, _evidence = self.admitted_snapshot(
            now=now,
            max_health_age_hours=max_health_age_hours,
        )
        return targets

    def summary(self, *, now: datetime, max_health_age_hours: int = 48) -> dict[str, Any]:
        admitted = self.admitted_targets(
            now=now,
            max_health_age_hours=max_health_age_hours,
        )
        return self._summary_for_admitted_snapshot(now=now, admitted=admitted)

    def _summary_for_admitted_snapshot(
        self, *, now: datetime, admitted: list[ProductionTarget],
    ) -> dict[str, Any]:
        """Report the already-validated runtime snapshot used by the caller.

        Only report aggregation lives here; it does not admit targets. Standalone
        summary() still loads and validates authoritative admission evidence.
        """
        current = _aware(now).isoformat()
        with self.repository.connect() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM source_discovery_targets"
            ).fetchone()[0]
            evidence = connection.execute(
                "SELECT COUNT(*) FROM source_discovery_evidence"
            ).fetchone()[0]
            health = connection.execute(
                "SELECT COUNT(*) FROM source_discovery_health_evidence"
            ).fetchone()[0]
            classifications = {
                row["latest_health_classification"]: row["count"]
                for row in connection.execute(
                    "SELECT latest_health_classification,COUNT(*) AS count "
                    "FROM source_discovery_targets "
                    "WHERE latest_health_classification IS NOT NULL "
                    "GROUP BY latest_health_classification"
                ).fetchall()
            }
            unchecked = connection.execute(
                "SELECT COUNT(*) FROM source_discovery_targets "
                "WHERE latest_health_checked_at IS NULL"
            ).fetchone()[0]
            due = connection.execute(
                "SELECT COUNT(*) AS total,"
                "SUM(CASE WHEN latest_health_checked_at IS NULL THEN 1 ELSE 0 END) "
                "AS unchecked,"
                "SUM(CASE WHEN admitted=1 OR admitted_at IS NOT NULL THEN 1 ELSE 0 END) "
                "AS previously_admitted "
                "FROM source_discovery_targets "
                "WHERE next_health_check_at IS NULL OR next_health_check_at<=?",
                (current,),
            ).fetchone()
        return {
            "discovered_targets": total,
            "discovery_evidence_rows": evidence,
            "health_evidence_rows": health,
            "latest_health_classifications": classifications,
            "health_unchecked_targets": unchecked,
            "health_due_targets": int(due["total"] or 0),
            "health_due_unchecked_targets": int(due["unchecked"] or 0),
            "health_due_previously_admitted_targets": int(
                due["previously_admitted"] or 0
            ),
            "runtime_admitted_targets": len(admitted),
        }
