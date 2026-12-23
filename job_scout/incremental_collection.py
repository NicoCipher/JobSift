from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field, model_validator

from job_scout.domain.models import Job
from job_scout.incremental_funnel import (
    BoardCheckpoint,
    IncrementalCheckpointStore,
    PostingCheckpointRecord,
)
from job_scout.production_registry import ProductionSourceRegistry

INCREMENTAL_SOURCES = frozenset({"greenhouse", "smartrecruiters"})


class IncrementalTargetState(BaseModel):
    """Persisted provider identity evidence frozen into one refresh plan."""

    model_config = ConfigDict(extra="forbid")

    source: str
    board_id: str
    known_source_job_ids: list[str] = Field(default_factory=list)
    active_posted_at_by_source_job_id: dict[str, datetime] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_state(self) -> IncrementalTargetState:
        known = self.known_source_job_ids
        if known != sorted(set(known)):
            raise ValueError("known provider ids must be unique and sorted")
        if not set(self.active_posted_at_by_source_job_id).issubset(known):
            raise ValueError("active freshness evidence must belong to a known provider id")
        return self


def snapshot_incremental_target_state(
    repository,
    registry: ProductionSourceRegistry,
    *, checkpoint: IncrementalCheckpointStore | None = None,
    observed_at: datetime | None = None,
    metrics: dict[str, int] | None = None,
) -> list[IncrementalTargetState]:
    """Freeze identity/freshness memory without exposing the production DB to workers."""

    approved = {
        (target.source, target.source_target().board_id.strip())
        for target in registry.targets
        if target.source in INCREMENTAL_SOURCES
    }
    if not approved:
        return []

    now = (observed_at or datetime.now(UTC)).astimezone(UTC)
    cached_states = []
    if checkpoint is not None:
        for source, board_id in sorted(approved):
            old = checkpoint.get(source, board_id)
            if not old or not old.planning_seeded_at or not old.last_checked_at:
                continue
            try:
                checked = datetime.fromisoformat(old.last_checked_at)
                seeded = datetime.fromisoformat(old.planning_seeded_at)
                if checked.utcoffset() is None or seeded.utcoffset() is None:
                    continue
                if not now - timedelta(hours=48) <= checked <= now or seeded > checked:
                    continue
                publications = {
                    pid: datetime.fromisoformat(record.pub)
                    for pid, record in sorted(old.postings.items())
                    if record.status == "active" and record.pub
                }
                if any(stamp.utcoffset() is None or stamp > now for stamp in publications.values()):
                    continue
                cached_states.append(IncrementalTargetState(
                    source=source, board_id=board_id,
                    known_source_job_ids=sorted(old.postings),
                    active_posted_at_by_source_job_id=publications,
                ))
            except (TypeError, ValueError):
                continue
        approved -= {(state.source, state.board_id) for state in cached_states}
    if metrics is not None:
        metrics.update(checkpoint_targets=len(cached_states), database_targets=len(approved))
    if not approved:
        return cached_states
    known: dict[tuple[str, str], set[str]] = {key: set() for key in approved}
    active_posted: dict[tuple[str, str], dict[str, datetime]] = {
        key: {} for key in approved
    }

    approved_pairs = sorted(approved)
    pair_batches = [
        approved_pairs[start : start + 400]
        for start in range(0, len(approved_pairs), 400)
    ]

    with repository.connect() as connection:
        def rows_for_approved_boards(table: str, columns: str):
            rows = []
            for pairs in pair_batches:
                placeholders = ",".join("(?,?)" for _ in pairs)
                parameters = tuple(value for pair in pairs for value in pair)
                rows.extend(
                    connection.execute(
                        f"SELECT {columns} FROM {table} "
                        f"WHERE (source,source_board_id) IN ({placeholders})",
                        parameters,
                    ).fetchall()
                )
            return rows

        # Current jobs are the authoritative live crawler memory. Restrict reads
        # to approved boards so retired targets do not consume planning bandwidth.
        if getattr(connection, "is_postgres", False):
            # Planning only needs the provider identity plus posted_at. Let Neon
            # extract that scalar instead of sending every full job description.
            active_rows = rows_for_approved_boards(
                "jobs",
                "source,source_board_id,source_job_id,"
                "payload_json::jsonb->>'posted_at' AS posted_at",
            )
            for row in active_rows:
                key = (row["source"], row["source_board_id"])
                source_job_id = row["source_job_id"]
                known[key].add(source_job_id)
                if row["posted_at"]:
                    active_posted[key][source_job_id] = datetime.fromisoformat(
                        row["posted_at"]
                    )
        else:
            active_rows = rows_for_approved_boards(
                "jobs",
                "source,source_board_id,source_job_id,payload_json",
            )
            for row in active_rows:
                key = (row["source"], row["source_board_id"])
                source_job_id = row["source_job_id"]
                known[key].add(source_job_id)
                job = Job.model_validate_json(row["payload_json"])
                if job.posted_at is not None:
                    active_posted[key][source_job_id] = job.posted_at

        # The ledger remembers pruned identities, preventing repeated hydration
        # of postings whose age was already unknown/stale in earlier runs.
        # Its query is scoped to approved board pairs, not every historical row.
        rows = rows_for_approved_boards(
            "job_identity_ledger",
            "source,source_board_id,source_job_id",
        )
        for row in rows:
            key = (row["source"], row["source_board_id"])
            known[key].add(row["source_job_id"])

    db_states = [
        IncrementalTargetState(
            source=source,
            board_id=board_id,
            known_source_job_ids=sorted(known[(source, board_id)]),
            active_posted_at_by_source_job_id=dict(
                sorted(active_posted[(source, board_id)].items())
            ),
        )
        for source, board_id in sorted(approved)
    ]

    if checkpoint is not None:
        stamp = now.isoformat()
        for state in db_states:
            # Seeds remember existing identities without claiming a complete live
            # observation. Unknown-age identities get no active publication token.
            checkpoint.put(BoardCheckpoint(
                provider=state.source, board_id=state.board_id,
                last_checked_at=stamp, planning_seeded_at=stamp,
                postings={pid: PostingCheckpointRecord(
                    pub=state.active_posted_at_by_source_job_id[pid].isoformat()
                    if pid in state.active_posted_at_by_source_job_id else None,
                    sig="", status="active" if pid in state.active_posted_at_by_source_job_id else "closed",
                    first_seen=stamp, last_seen=stamp,
                ) for pid in state.known_source_job_ids},
            ))
    return sorted(cached_states + db_states, key=lambda state: (state.source, state.board_id))
