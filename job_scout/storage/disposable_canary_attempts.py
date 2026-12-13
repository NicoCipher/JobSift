"""SQLite-only admission rehearsal; not connected to live workflows."""

from job_scout.canary_slot import CanaryAttempt, CanarySlot, choose_canary_slot
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_canary_runner import core_cohort_completed


class DisposableCanaryAttempts:
    def __init__(self, repository: SQLiteRepository) -> None:
        if type(repository) is not SQLiteRepository:
            raise ValueError("This rehearsal only runs against a disposable SQLite repository")
        self._repository = repository
        with repository.connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS test_optional_ats_attempts ("
                "cohort INTEGER PRIMARY KEY CHECK(cohort>=0), provider TEXT NOT NULL,"
                "board TEXT NOT NULL, completed INTEGER NOT NULL CHECK(completed IN (0,1)))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS test_optional_ats_board "
                "ON test_optional_ats_attempts(provider,board,cohort DESC)"
            )

    def reserve(
        self, cohort: int, receipt: object, *, workable_enabled: bool, breezy_enabled: bool
    ) -> CanarySlot | None:
        if not core_cohort_completed(receipt, cohort) or not (workable_enabled or breezy_enabled):
            return None
        with self._repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            newest = connection.execute(
                "SELECT MAX(cohort) FROM test_optional_ats_attempts"
            ).fetchone()[0]
            if newest is not None and newest >= cohort:
                return None
            # One last attempt per approved board, not unbounded job rows or listings.
            rows = connection.execute(
                "SELECT a.cohort,a.provider,a.board,a.completed FROM test_optional_ats_attempts a "
                "JOIN (SELECT provider,board,MAX(cohort) cohort FROM test_optional_ats_attempts "
                "GROUP BY provider,board) last ON (a.cohort=last.cohort)"
            ).fetchall()
            history = tuple(
                CanaryAttempt(row[0], CanarySlot(row[1], row[2]), bool(row[3])) for row in rows
            )
            slot = choose_canary_slot(
                cohort,
                workable_enabled=workable_enabled,
                breezy_enabled=breezy_enabled,
                history=history,
            )
            if slot is not None:
                connection.execute(
                    "INSERT INTO test_optional_ats_attempts (cohort,provider,board,completed) VALUES (?,?,?,0)",
                    (cohort, slot.provider, slot.board),
                )
            return slot

    def complete(self, cohort: int, slot: CanarySlot) -> bool:
        with self._repository.connect() as connection:
            return (
                connection.execute(
                    "UPDATE test_optional_ats_attempts SET completed=1 "
                    "WHERE cohort=? AND provider=? AND board=? AND completed=0",
                    (cohort, slot.provider, slot.board),
                ).rowcount
                == 1
            )
