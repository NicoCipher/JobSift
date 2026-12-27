"""Prospective exact official Greenhouse pair holds; never merge delivery groups."""
from __future__ import annotations

import hashlib
import json
import re

PAIR = "greenhouse_parent_pair_sha256"
CONFLICT = "greenhouse_parent_pair_conflict"
_SHA = re.compile(r"[0-9a-f]{64}")


def official_pair(internal, requisition):
    # Greenhouse's public internal_job_id is numeric; requisition is a
    # case-sensitive employer string. Neither alone identifies a vacancy.
    if type(internal) is not int or internal <= 0:
        return None
    if type(requisition) is not str or not requisition or requisition != requisition.strip() or len(requisition) > 200:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in requisition):
        return None
    return hashlib.sha256(json.dumps([internal, requisition], separators=(",", ":")).encode()).hexdigest()


def valid_pair(value):
    return value if isinstance(value, str) and _SHA.fullmatch(value) else None


def pair_metadata(job):
    if job.source != "greenhouse":
        return {}
    pair = valid_pair(job.raw_metadata.get(PAIR))
    return {**({PAIR: pair} if pair else {}),
            **({CONFLICT: True} if job.raw_metadata.get(CONFLICT) is True else {})}


def preserve_pair(job, previous, conflict):
    if job.source != "greenhouse":
        return
    prior = valid_pair(previous)
    incoming = valid_pair(job.raw_metadata.get(PAIR))
    if prior:
        job.raw_metadata[PAIR] = prior
    if conflict in (True, 1, "true") or (prior and incoming and prior != incoming):
        # Never silently replace the original exact witness on a thin or
        # contradictory same-post refresh. The conflicting post stays held.
        job.raw_metadata[CONFLICT] = True


def compact_metadata(job):
    from job_scout.compact_core_proof import MARKER, compact_dedupe_key, requires_compact_proof

    if requires_compact_proof(job):
        return {MARKER: {"scope": None, "dedupe_sha256": compact_dedupe_key(job)}}
    if job.source in {"workable", "ashby"} and job.raw_metadata.get("employer_publication_required") is True:
        return {"employer_publication_required": True}
    return pair_metadata(job)


def field(c, alias, key):
    if getattr(c, "is_postgres", False):
        return f"{alias}.payload_json::jsonb->'raw_metadata'->>'{key}'"
    return f"json_extract({alias}.payload_json,'$.raw_metadata.{key}')"


def pair_holds(c, jobs):
    """Read only matching IDs, never descriptions; includes all clients/regions."""
    ids = tuple(dict.fromkeys(job.id for job in jobs if job.source == "greenhouse"))
    held = set()
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        placeholders = ",".join("?" for _ in chunk)
        current, other = field(c, "j", PAIR), field(c, "p", PAIR)
        conflict = field(c, "j", CONFLICT)
        true = "'true'" if getattr(c, "is_postgres", False) else "1"
        rows = c.execute(
            "SELECT DISTINCT a.id FROM jobs a "
            "JOIN posting_delivery_groups ag ON ag.job_id=a.id "
            "JOIN posting_delivery_groups wg ON wg.group_id=ag.group_id "
            "JOIN jobs j ON j.id=wg.job_id AND j.source=a.source "
            "AND LOWER(j.source_board_id)=LOWER(a.source_board_id) "
            f"WHERE a.source='greenhouse' AND a.id IN ({placeholders}) "
            f"AND ({conflict}={true} OR ({current} IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM jobs p WHERE p.source=j.source "
            "AND LOWER(p.source_board_id)=LOWER(j.source_board_id) "
            f"AND p.source_job_id<>j.source_job_id AND {other}={current})))",
            chunk,
        ).fetchall()
        held.update(row[0] for row in rows)
    return held


def pair_group_exposure(c, job, *, has_batches):
    """A pair witness must survive when its existing group has a receipt."""
    metadata = pair_metadata(job)
    if not metadata:
        return False
    if metadata.get(CONFLICT):
        return True
    batch = (" OR EXISTS (SELECT 1 FROM daily_batch_items i JOIN daily_batches b ON b.batch_id=i.batch_id "
             "WHERE i.delivery_group_id=g.group_id AND b.export_after_sha256 IS NOT NULL)" if has_batches else "")
    return c.execute(
        "SELECT 1 FROM posting_delivery_groups g WHERE g.job_id=? AND ("
        "EXISTS (SELECT 1 FROM group_deliveries d WHERE d.group_id=g.group_id)" + batch + ")",
        (job.id,),
    ).fetchone() is not None
