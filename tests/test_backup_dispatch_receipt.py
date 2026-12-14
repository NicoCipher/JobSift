from dataclasses import replace
from datetime import UTC, datetime

import pytest

from job_scout.backup_dispatch_receipt import (
    BackupIntent,
    DispatchReceipt,
    reconcile_backup_dispatch,
)

INTENT = BackupIntent(
    "timer-20261213T1255Z", "a" * 32, "b" * 40, 42,
    datetime(2026, 12, 13, 12, 57, 0, 123, tzinfo=UTC),
)
ROW = {
    "id": 123456,
    "workflow_id": 372329489,
    "display_title": f"JobSift backup timer {INTENT.slot} [{INTENT.request_id}]",
    "repository": {"full_name": "NicoCipher/JobSift"},
    "head_repository": {"full_name": "NicoCipher/JobSift"},
    "head_branch": "main",
    "head_sha": INTENT.head_sha,
    "actor": {"id": 42},
    "triggering_actor": {"id": 42},
    "event": "workflow_dispatch",
    "run_attempt": 1,
    "created_at": "2026-12-13T12:57:00Z",
}


def match(*rows, complete=True, intent=INTENT):
    return reconcile_backup_dispatch(intent, rows, complete_scan=complete)


def test_receipt_is_scoped_to_dispatch_not_success():
    assert match({**ROW, "status": "queued"}) == DispatchReceipt("matched", 123456)
    assert match({**ROW, "conclusion": "failure"}) == DispatchReceipt("matched", 123456)
    assert match() == DispatchReceipt("missing")
    assert match(ROW, complete=False) == DispatchReceipt("incomplete")
    assert match(ROW, {**ROW, "id": 123457}) == DispatchReceipt("ambiguous")
    assert match({**ROW, "display_title": ROW["display_title"][:-1]}) == DispatchReceipt("missing")


@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        ("id", True),
        ("workflow_id", 3),
        ("repository", {"full_name": "different/JobSift"}),
        ("head_repository", {"full_name": "different/JobSift"}),
        ("head_branch", "develop"),
        ("head_sha", "not-a-commit"),
        ("actor", {"id": "42"}),
        ("triggering_actor", {"id": 7}),
        ("event", "schedule"),
        ("run_attempt", True),
        ("run_attempt", 2),
        ("created_at", "2026-12-13T12:56:59Z"),
        ("created_at", "2026-12-13T13:15:00Z"),
        ("created_at", "2026-12-13T12:57:00"),
    ],
)
def test_similar_rows_must_not_clear_a_pending_intent(field, wrong):
    assert match({**ROW, field: wrong}) == DispatchReceipt("invalid")


@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        ("slot", "timer-20260229T1255Z"),
        ("slot", "timer-20261213T1256Z"),
        ("request_id", "A" * 32),
        ("head_sha", "bogus"),
        ("actor_id", 0),
        ("reserved_at", datetime(2026, 12, 13, 12, 57)),
        ("reserved_at", datetime(2026, 12, 13, 13, 15, tzinfo=UTC)),
    ],
)
def test_invalid_intents_are_not_reconciled(field, wrong):
    assert match(ROW, intent=replace(INTENT, **{field: wrong})) == DispatchReceipt("invalid")


@pytest.mark.parametrize("returned_id", [None, 123456])
def test_main_move_holds_exact_reservation_even_if_dispatch_returned_a_run_id(returned_id):
    moved = {**ROW, "head_sha": "c" * 40}
    assert reconcile_backup_dispatch(
        INTENT, [moved], complete_scan=True, returned_run_id=returned_id
    ) == DispatchReceipt("head_changed", 123456)
    assert reconcile_backup_dispatch(
        INTENT, [ROW], complete_scan=True, returned_run_id=returned_id
    ) == DispatchReceipt("matched", 123456)


def test_returned_run_id_and_head_change_do_not_bypass_identity_or_ambiguity():
    moved = {**ROW, "head_sha": "c" * 40}
    assert reconcile_backup_dispatch(
        INTENT, [moved], complete_scan=True, returned_run_id=123457
    ) == DispatchReceipt("invalid")
    assert match({**moved, "actor": {"id": 43}}) == DispatchReceipt("invalid")
    assert match(ROW, moved) == DispatchReceipt("ambiguous")


def test_dual_metadata_for_one_run_is_ambiguous_even_if_only_one_title_matches():
    conflicting = {**ROW, "display_title": "Different title", "status": "completed"}
    matching = {**ROW, "status": "queued"}
    assert match(conflicting, matching) == DispatchReceipt("ambiguous")
    assert match(matching, conflicting) == DispatchReceipt("ambiguous")
