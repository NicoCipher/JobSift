"""Read-only attribution for historical blocks on an explicit saved batch.

Timestamps can rule out later evidence. Group edges and member URLs were not
snapshotted, so this reconstructs only possible evidence, never exact causes.
The caller supplies a disposable or explicitly authorized read-only connection.
"""

from datetime import datetime
from typing import Any


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def explain_historical_blocks(
    connection: Any, *, batch_id: str, client_id: str, destination: str
) -> dict[str, int]:
    """Count scoped signals without returning URLs or changing selection."""
    if not all(isinstance(v, str) and v.strip() for v in (batch_id, client_id, destination)):
        raise ValueError("An exact batch, client and destination are required")
    batch = connection.execute(
        "SELECT assembled_at FROM daily_batches WHERE batch_id=? AND client_id=? AND destination=?",
        (batch_id, client_id, destination),
    ).fetchone()
    if batch is None:
        raise ValueError("Batch does not belong to this client and destination")
    assembled = _parse_time(batch[0])
    if assembled is None:
        raise ValueError("Batch assembly time cannot be verified")
    rows = connection.execute(
        """
        WITH members AS (
          SELECT c.job_id AS candidate_id, c.delivery_group_id AS saved_group,
             current_group.group_id AS current_group, member.job_id AS evidence_job_id,
             j.first_seen_at, j.source, j.source_board_id, j.source_job_id, j.canonical_url
          FROM daily_batch_candidates c
          LEFT JOIN posting_delivery_groups current_group ON current_group.job_id=c.job_id
          LEFT JOIN posting_delivery_groups member ON member.group_id=c.delivery_group_id
             AND current_group.group_id=c.delivery_group_id
          LEFT JOIN jobs j ON j.id=member.job_id
          WHERE c.batch_id=? AND c.disposition='historical'
        )
        SELECT candidate_id, saved_group, current_group,
            evidence_job_id, first_seen_at, 'state' AS evidence_source, NULL AS observed_at FROM members
        UNION ALL
        SELECT m.candidate_id, m.saved_group, m.current_group,
            m.evidence_job_id, m.first_seen_at, 'import', h.imported_at
        FROM members m JOIN historical_job_links h ON h.client_id=? AND
            ((h.source=m.source AND h.source_board_id=m.source_board_id
              AND h.source_job_id=m.source_job_id) OR h.normalized_url=m.canonical_url)
        UNION ALL
        SELECT m.candidate_id, m.saved_group, m.current_group,
            m.evidence_job_id, m.first_seen_at, 'observed', d.first_observed_at
        FROM members m JOIN destination_observed_links d ON d.client_id=? AND d.destination=? AND
            ((d.source=m.source AND d.source_board_id=m.source_board_id
              AND d.source_job_id=m.source_job_id) OR d.normalized_url=m.canonical_url)
        UNION ALL
        SELECT c.job_id, c.delivery_group_id, current_group.group_id,
            d.job_id, NULL, 'delivery', d.exported_at
        FROM daily_batch_candidates c
        JOIN group_deliveries d ON d.group_id=c.delivery_group_id AND d.client_id=? AND d.destination=?
        LEFT JOIN posting_delivery_groups current_group ON current_group.job_id=c.job_id
        WHERE c.batch_id=? AND c.disposition='historical'
        LIMIT 10001
        """,
        (batch_id, client_id, client_id, destination, client_id, destination, batch_id),
    ).fetchall()
    if len(rows) > 10000:
        raise ValueError("History replay exceeds the bounded diagnostic size")
    flags: dict[str, set[str]] = {}
    for job_id, saved, current, evidence_id, first_seen, source, seen_at in rows:
        state = flags.setdefault(job_id, set())
        if not current or current != saved:
            state.add("group_changed")
        # A journal record speaks for the saved group, even if live group
        # edges have since moved. Timestamp evidence is not interchangeable
        # with an exact historical import or destination observation.
        if source == "delivery":
            exported = _parse_time(seen_at)
            if exported is None:
                state.add("undated")
            else:
                state.add("same_scope_delivery" if exported <= assembled else "delivery_after_assembly")
            continue
        if source == "state" or "group_changed" in state:
            continue
        observed_time, member_time = _parse_time(seen_at), _parse_time(first_seen)
        if observed_time is None or member_time is None:
            state.add("undated")
        elif max(observed_time, member_time) > assembled:
            state.add("later_evidence")
        else:
            state.add(f"{'direct' if evidence_id == job_id else 'peer'}_{source}")
    counts = dict.fromkeys(
        ("blocked_postings", "direct_import", "direct_observed", "group_only", "unresolved",
         "later_evidence", "group_changed", "undated", "same_scope_delivery", "delivery_after_assembly"), 0
    )
    for state in flags.values():
        counts["blocked_postings"] += 1
        for reason in (
            "direct_import", "direct_observed", "later_evidence", "group_changed", "undated",
            "same_scope_delivery", "delivery_after_assembly",
        ):
            counts[reason] += int(reason in state)
        direct = state & {"direct_import", "direct_observed"}
        peer = state & {"peer_import", "peer_observed"}
        counts["group_only"] += int(bool(peer and not direct))
        counts["unresolved"] += int(not direct and not peer)
    return counts
