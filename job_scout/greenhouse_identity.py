"""Compact first-party identity for aliases of one Greenhouse vacancy."""

import json
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from job_scout.dedupe.resolver import delivery_keys
from job_scout.domain.models import Job

_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_REQ = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,127}")
_POST = re.compile(r"[1-9][0-9]{0,18}")


def greenhouse_vacancy_key(
    board: str, post_id: str, url: str, internal_id: object, requisition: object,
) -> tuple[str, str] | None:
    # Both identifiers are required. A requisition on its own is not globally
    # unique and an invalid or contradictory record adds no evidence.
    if (
        type(internal_id) is not int or not 0 < internal_id < 10**19
        or not isinstance(requisition, str) or not _REQ.fullmatch(requisition.strip())
        or not _BOARD.fullmatch(board) or not _POST.fullmatch(post_id)
    ):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (
        parsed.scheme != "https" or parsed.netloc not in _HOSTS
        or parsed.path.rstrip("/") != f"/{board}/jobs/{post_id}"
    ):
        return None
    return ("greenhouse-vacancy-v1", json.dumps(
        [board, internal_id, requisition.strip()], separators=(",", ":"),
    ))


def vacancy_key_for_job(job: Job) -> tuple[str, str] | None:
    if job.source != "greenhouse":
        return None
    metadata = getattr(job, "raw_metadata", None)
    if not isinstance(metadata, dict):
        return None
    return greenhouse_vacancy_key(
        job.source_board_id, job.source_job_id, str(job.job_url),
        metadata.get("greenhouse_internal_job_id"),
        metadata.get("greenhouse_requisition_id"),
    )


def persisted_delivery_keys(job: Job) -> set[tuple[str, str]]:
    keys = delivery_keys(job)
    vacancy = vacancy_key_for_job(job)
    if vacancy is not None:
        keys.add(vacancy)
    return keys


def verified_posting_time(job: Job, observed_at: datetime) -> str | None:
    raw = job.raw_metadata.get("first_published")
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.utcoffset() is None or stamp > observed_at:
        return None
    return stamp.astimezone(UTC).isoformat(timespec="microseconds")


def record_greenhouse_vacancy_history(connection, jobs, observed_at: datetime) -> None:
    earliest: dict[str, str] = {}
    pairs: dict[tuple[str, str], str] = {}
    dated = set()
    for job in jobs:
        key = vacancy_key_for_job(job)
        if key is None:
            continue
        route = (job.source_board_id, job.source_job_id)
        if route in pairs and pairs[route] != key[1]:
            raise ValueError("conflicting official Greenhouse posting identity")
        pairs[route] = key[1]
        stamp = verified_posting_time(job, observed_at)
        if not stamp:
            continue
        dated.add(route)
        if key[1] not in earliest or stamp < earliest[key[1]]:
            earliest[key[1]] = stamp
    # Bounded set-oriented writes and reads; avoid a database round trip
    # for every Greenhouse listing. The enclosing writer lock is authoritative.
    routes = sorted(pairs)
    for start in range(0, len(routes), 400):
        chunk = routes[start:start + 400]
        values = ",".join("(?,?,?)" for _ in chunk)
        connection.execute(
            "INSERT INTO greenhouse_vacancy_postings(board,posting_id,vacancy_key) "
            f"VALUES {values} ON CONFLICT(board,posting_id) DO NOTHING",
            [v for route in chunk for v in (*route, pairs[route])],
        )
        keys_sql = ",".join("(?,?)" for _ in chunk)
        actual = {
            (r["board"], r["posting_id"]): r["vacancy_key"]
            for r in connection.execute(
                "SELECT board,posting_id,vacancy_key FROM greenhouse_vacancy_postings "
                f"WHERE (board,posting_id) IN ({keys_sql})",
                [v for route in chunk for v in route],
            ).fetchall()
        }
        if actual != {route: pairs[route] for route in chunk}:
            raise ValueError("conflicting official Greenhouse posting identity")
        clear = [route for route in chunk if route in dated]
        if clear:
            placeholders = ",".join("(?,?)" for _ in clear)
            connection.execute(
                "DELETE FROM greenhouse_unresolved_postings "
                f"WHERE (board,posting_id) IN ({placeholders})",
                [v for route in clear for v in route],
            )
    rows = sorted(earliest.items())
    for start in range(0, len(rows), 400):
        chunk = rows[start:start + 400]
        placeholders = ",".join("(?,?)" for _ in chunk)
        connection.execute(
            "INSERT INTO greenhouse_vacancy_history (vacancy_key,first_published_at) "
            f"VALUES {placeholders} ON CONFLICT(vacancy_key) DO UPDATE SET "
            "first_published_at=excluded.first_published_at "
            "WHERE excluded.first_published_at < greenhouse_vacancy_history.first_published_at",
            [item for pair in chunk for item in pair],
        )


def bind_greenhouse_posting(connection, board: str, posting_id: str, key: str) -> None:
    connection.execute(
        "INSERT INTO greenhouse_vacancy_postings (board,posting_id,vacancy_key) "
        "VALUES (?,?,?) ON CONFLICT(board,posting_id) DO NOTHING",
        (board, posting_id, key),
    )
    row = connection.execute(
        "SELECT vacancy_key FROM greenhouse_vacancy_postings WHERE board=? AND posting_id=?",
        (board, posting_id),
    ).fetchone()
    if row is None or row["vacancy_key"] != key:
        raise ValueError("conflicting official Greenhouse posting identity")
    connection.execute(
        "DELETE FROM greenhouse_unresolved_postings WHERE board=? AND posting_id=?",
        (board, posting_id),
    )
