"""Read-only attribution for historical blocks on an explicit saved batch.

The caller supplies an already-open disposable or explicitly authorized
read-only connection. This module never opens a database or selects jobs.
"""

from typing import Any


def explain_historical_blocks(
    connection: Any, *, batch_id: str, client_id: str, destination: str
) -> dict[str, int]:
    """Return counts, not job URLs. Never interpret missing evidence as approval."""
    if not all(isinstance(v, str) and v.strip() for v in (batch_id, client_id, destination)):
        raise ValueError("An exact batch, client and destination are required")
    batch = connection.execute(
        "SELECT 1 FROM daily_batches WHERE batch_id=? AND client_id=? AND destination=?",
        (batch_id, client_id, destination),
    ).fetchone()
    if batch is None:
        raise ValueError("Batch does not belong to this client and destination")
    rows = connection.execute(
        """
        SELECT c.job_id, c.delivery_group_id, current_group.group_id,
           member.job_id AS evidence_job_id,
           EXISTS (SELECT 1 FROM historical_job_links h
             WHERE h.client_id=? AND
             ((h.source=j.source AND h.source_board_id=j.source_board_id
               AND h.source_job_id=j.source_job_id) OR h.normalized_url=j.canonical_url)) AS imported,
           EXISTS (SELECT 1 FROM destination_observed_links d
             WHERE d.client_id=? AND d.destination=? AND
             ((d.source=j.source AND d.source_board_id=j.source_board_id
               AND d.source_job_id=j.source_job_id) OR d.normalized_url=j.canonical_url)) AS observed
        FROM daily_batch_candidates c
        LEFT JOIN posting_delivery_groups current_group ON current_group.job_id=c.job_id
        LEFT JOIN posting_delivery_groups member ON member.group_id=c.delivery_group_id
           AND current_group.group_id=c.delivery_group_id
        LEFT JOIN jobs j ON j.id=member.job_id
        WHERE c.batch_id=? AND c.disposition='historical'
        ORDER BY c.job_id, member.job_id
        LIMIT 10001
        """,
        (client_id, client_id, destination, batch_id),
    ).fetchall()
    if len(rows) > 10000:
        raise ValueError("History replay exceeds the bounded diagnostic size")
    flags: dict[str, set[str]] = {}
    for job_id, saved_group, current_group, evidence_job_id, imported, observed in rows:
        state = flags.setdefault(job_id, set())
        if not current_group or current_group != saved_group:
            state.add("group_changed")
            continue
        if imported:
            state.add("direct_import" if evidence_job_id == job_id else "peer_import")
        if observed:
            state.add("direct_observed" if evidence_job_id == job_id else "peer_observed")
    counts = dict.fromkeys(
        ("blocked_postings", "direct_import", "direct_observed", "group_only", "unresolved"), 0
    )
    for state in flags.values():
        counts["blocked_postings"] += 1
        counts["direct_import"] += int("direct_import" in state)
        counts["direct_observed"] += int("direct_observed" in state)
        direct = state & {"direct_import", "direct_observed"}
        peer = state & {"peer_import", "peer_observed"}
        counts["group_only"] += int(bool(peer and not direct))
        counts["unresolved"] += int(not direct and not peer)
    return counts
