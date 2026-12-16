"""Shared preflight for the two draft workflows. No live schema or meter writes.

A trusted meter must provision one project row in the same database, advance
used_bytes monotonically, and refresh measured_at without clearing claims.
Hold every claim through period end, including failed and ambiguous starts.
Only a verified new billing period may replace the ledger. Include preflight
traffic, meter lag and uncoordinated consumers in other_bytes. Missing bounds
disable admission. A reservation cannot enforce the provider's network limit.
"""
import os
import sys

# For isolated rehearsal / separately reviewed provisioning only.
SCHEMA = """
CREATE TABLE jobsift_neon_budget (
    project text PRIMARY KEY,
    period_start timestamptz NOT NULL,
    period_end timestamptz NOT NULL,
    measured_at timestamptz NOT NULL,
    used_bytes bigint NOT NULL CHECK (used_bytes >= 0),
    other_bytes bigint CHECK (other_bytes > 0),
    delivery_bytes bigint CHECK (delivery_bytes > 0),
    discovery_bytes bigint CHECK (discovery_bytes > 0),
    reserved_bytes bigint NOT NULL DEFAULT 0 CHECK (reserved_bytes >= 0),
    claims jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(claims)='object')
)
"""

PROJECT = "withered-sound-28731894"
FREE = 5_000_000_000
RESERVE = 1_000_000_000


def claim(connection, workload, attempt):
    """One committed UPDATE, or no permission. Requires a fresh connection."""
    if workload not in ("delivery", "discovery") or not attempt or not connection.autocommit:
        raise ValueError("invalid budget request")
    key = workload + ":" + attempt
    # READ COMMITTED rechecks the predicate against the winner's updated row.
    # NOWAIT-style short timeout avoids holding workflow locks for a long wait.
    with connection.transaction():
        connection.execute("SET LOCAL lock_timeout = '1s'")
        connection.execute("SET LOCAL statement_timeout = '3s'")
        row = connection.execute("""
            UPDATE jobsift_neon_budget
               SET reserved_bytes = reserved_bytes + CASE WHEN %(delivery)s
                     THEN delivery_bytes ELSE discovery_bytes END,
                   claims = claims || jsonb_build_object(%(key)s::text,
                     CASE WHEN %(delivery)s THEN delivery_bytes ELSE discovery_bytes END)
             WHERE project = %(project)s
               AND period_start <= measured_at
               AND measured_at BETWEEN clock_timestamp() - interval '60 seconds'
                                   AND clock_timestamp()
               AND period_end > clock_timestamp() + interval '31 minutes'
               AND NOT (claims ? %(key)s::text)
               AND used_bytes + other_bytes + reserved_bytes +
                   CASE WHEN %(delivery)s THEN delivery_bytes ELSE discovery_bytes END
                   <= %(available)s
             RETURNING reserved_bytes
        """, dict(project=PROJECT, delivery=workload == "delivery",
                  key=key, available=FREE-RESERVE)).fetchone()
    return row is not None


def main(workload):
    import psycopg
    allowed = False
    try:
        attempt = os.environ["GITHUB_RUN_ID"] + ":" + os.environ["GITHUB_RUN_ATTEMPT"]
        url = os.environ["NEON_DATABASE_URL"].strip()
        if not url:
            raise ValueError("missing database")
        with psycopg.connect(url, autocommit=True, connect_timeout=5) as connection:
            allowed = claim(connection, workload, attempt)
    except (psycopg.Error, KeyError, ValueError):
        allowed = False
        print("Budget ledger unavailable or claim uncertain.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("allowed=" + str(allowed).lower(), file=out)
    if not allowed:
        print("::notice::No confirmed Neon reservation. Skipping this attempt.")


if __name__ == "__main__":
    main(sys.argv[1])
