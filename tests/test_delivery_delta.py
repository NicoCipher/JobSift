from __future__ import annotations

import json
from copy import deepcopy
from datetime import timedelta

import pytest
import test_client_sheet_destinations as helpers
from pydantic import HttpUrl

from job_scout.delivery_delta import main, reconcile
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

LINK = "https://job-boards.greenhouse.io/acme/jobs/1"
OLD_ALIAS = "https://boards.greenhouse.io/acme/jobs/1?utm_source=old"
MANUAL = "https://example.org/manual-job"


@pytest.fixture
def captured(tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "CLIENT", "nicocipher")
    original = helpers.job
    monkeypatch.setattr(helpers, "job", lambda: original().model_copy(update={"canonical_url": HttpUrl(LINK), "job_url": HttpUrl(LINK)}))
    repository = SQLiteRepository(tmp_path / "offline.sqlite3")
    sheet = helpers.FakeClientSheet()
    destination = helpers.register(repository, sheet)
    batch = helpers.prepared(repository, destination)
    store = DailyBatchStore(repository)
    opening = batch.assembled_at - timedelta(seconds=1)

    def capture(time):
        return {
            "client_id": destination.client_id,
            "destination": destination.logical_uri,
            "config_sha256": destination.config_sha256,
            "captured_at": time.isoformat(),
            "complete": True,
            "rows": deepcopy(sheet.values),
        }

    before = capture(opening)
    # Persist a journal but simulate receipt loss. A visible row with an
    # unresolved append is not confirmed, and reconciliation must not resend.
    sheet.uncertain = True
    kwargs = {"repository": repository, "batch_id": batch.batch_id, "sheets_gateway": sheet}
    assert finalize_daily_batch(**kwargs).status == "failed"
    failed = store.get(batch.batch_id)
    delivered = finalize_daily_batch(reconcile_only=True, **kwargs)
    assert delivered.status == "delivered"
    assert sheet.append_calls == 1

    journal = store.export_journal(delivered.batch_id, expected_generation_id=delivered.generation_id)
    receipt = {
        "batch": delivered.model_dump(mode="json"),
        "generation_id": delivered.generation_id,
        "frozen_rows": store.export_rows(delivered.batch_id),
        "before": before,
        "after": capture(delivered.delivered_at),
        "export_before_sha256": journal[0],
        "export_after_sha256": journal[1],
    }
    # Exclude a manually added link and a repeated confirmed URL row.
    sheet.values[1][4] = "Applied"  # Client-owned Status changes do not change journal proof.
    sheet.values.extend([["Other job", "Manual", MANUAL], sheet.values[1].copy()])
    evidence = {
        "registration": destination.model_dump(mode="json"),
        "before": before,
        "after": capture(delivered.delivered_at + timedelta(seconds=1)),
        "history": [
            {"client_id": client, "links": [], "delivery_group_ids": [], "complete": True, "as_of": opening.isoformat()}
            for client in ("nicocipher", "europe_software_remote_v1")
        ],
        "receipts": [receipt],
    }
    return evidence, failed


def test_reconciles_real_journal_and_counts_visible_distinct_links_not_matches(captured):
    evidence, _ = captured
    assert reconcile(evidence) == {
        "new_links": [LINK],
        "unique_new": 1,
        "added_without_confirmation": 1,
        "confirmed_missing_from_sheet": 0,
        "confirmed_already_present": 0,
        "confirmed_prior_or_duplicate": 0,
        "duplicate_rows_added": 1,
        "rows_removed": 0,
    }


def test_unresolved_append_never_counts_even_when_visible(captured):
    evidence, failed = captured
    evidence["receipts"][0]["batch"] = failed.model_dump(mode="json")
    assert reconcile(evidence)["unique_new"] == 0
    assert reconcile(evidence)["added_without_confirmation"] == 2


@pytest.mark.parametrize("kind", ["opening", "peer_alias", "peer_delivery_group", "hidden_at_close"])
def test_prior_appearance_and_lost_visibility_do_not_count(captured, kind):
    evidence, _ = captured
    if kind == "opening":
        evidence["before"] = {**evidence["before"], "rows": evidence["after"]["rows"]}
    elif kind == "peer_alias":
        evidence["history"][1]["links"].append(OLD_ALIAS)
    elif kind == "peer_delivery_group":
        evidence["history"][1]["delivery_group_ids"].append(evidence["receipts"][0]["batch"]["items"][0]["delivery_group_id"])
    else:
        evidence["after"]["rows"] = [row for row in evidence["after"]["rows"] if row[2] != LINK]
    report = reconcile(evidence)
    assert report["unique_new"] == 0
    if kind == "hidden_at_close":
        assert report["confirmed_missing_from_sheet"] == 1


@pytest.mark.parametrize("error", ["no_peer", "wrong_destination", "fake_hash", "tampered_after_image", "incomplete", "wrong_generation", "duplicate_receipt"])
def test_incomplete_or_mixed_evidence_fails_closed(captured, error):
    evidence, _ = captured
    receipt = evidence["receipts"][0]
    if error == "no_peer":
        evidence["history"].pop()
    elif error == "wrong_destination":
        evidence["after"]["destination"] = "client-sheet://someone-else"
    elif error == "fake_hash":
        receipt["export_after_sha256"] = "a" * 64
    elif error == "tampered_after_image":
        receipt["after"]["rows"][1][2] = "https://example.org/other"
    elif error == "incomplete":
        evidence["before"]["complete"] = False
    elif error == "wrong_generation":
        receipt["generation_id"] = "wrong"
    else:
        evidence["receipts"].append(deepcopy(receipt))
    with pytest.raises(ValueError):
        reconcile(evidence)


def test_cli_outputs_counts_only_by_default(captured, tmp_path, monkeypatch, capsys):
    evidence, _ = captured
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence))
    monkeypatch.setattr("sys.argv", ["job_scout.delivery_delta", str(path)])
    main()
    result = capsys.readouterr().out
    assert LINK not in result and MANUAL not in result
    assert json.loads(result)["unique_new"] == 1
