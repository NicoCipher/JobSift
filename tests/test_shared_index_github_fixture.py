"""Synthetic Git wire contract for isolated quota journal; no network."""
import base64
import hashlib
import json
import unittest
from datetime import timedelta
from threading import Lock

import httpx
from test_shared_index_slot_checkpoint import NOW, _seed

from job_scout.storage.shared_index_checkpoint_encryption import seal_counter_checkpoint
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_github_fixture import (
    COMMIT_MESSAGE,
    JOURNAL_REF,
    OWNER_ID,
    REF_SUFFIX,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    ROOT,
    STATE_PATH,
    IndexGitHubJournalFixtureTransport,
    IndexJournalFixtureWriter,
    _git_sha,
    _tree_sha,
)
from job_scout.storage.shared_index_journal import (
    IndexCheckpointPin,
    IndexCheckpointRecord,
    IndexJournalHeld,
    IndexQuotaJournal,
)
from job_scout.storage.shared_index_quota import ProviderFloor
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan

KEY = b"x"*32
TOKEN = "fixture-not-a-real-github-token"


class GitFixture:
    """Atomic fake nonforce ref update, content addressed tree/blob, no network."""

    def __init__(self, mode=None, barrier=None):
        self.mode, self.barrier = mode, barrier
        self.lock = Lock()
        self.head = "c" * 40
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.calls = []
        self.patches = 0
        self.parent = "d" * 40
        ciphertext = seal_counter_checkpoint(
            decode_counter_checkpoint(_seed()), key=KEY, repository_id=REPOSITORY_ID,
            ref=JOURNAL_REF, parent=self.parent)
        blob = _git_sha("blob", ciphertext)
        tree = _tree_sha(blob)
        self.blobs[blob] = ciphertext
        self.trees[tree] = blob
        self.commits[self.head] = (self.parent, tree)

    def record(self):
        previous, tree = self.commits[self.head]
        return IndexCheckpointRecord(self.head, previous, self.blobs[self.trees[tree]])

    def ref(self):
        return {"ref": JOURNAL_REF, "object": {"type": "commit", "sha": self.head}}

    def tree(self, sha):
        blob = self.trees[sha]
        return {"sha": sha, "truncated": False, "tree": [
            {"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": blob, "size": len(self.blobs[blob])}
        ]}

    def __call__(self, request):
        assert request.url.scheme == "https" and request.url.host == "api.github.com"
        assert str(request.url).startswith(ROOT) and not request.url.query
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert request.headers["Accept-Encoding"] == "identity"
        assert "cookie" not in request.headers
        path = str(request.url).removeprefix(ROOT)
        method = request.method
        body = json.loads(request.content) if request.content else None
        with self.lock:
            self.calls.append((method, path, body))
        if method == "PATCH" and self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            return self._respond(method, path, body)

    def _respond(self, method, path, body):
        if method == "GET" and path == "":
            return httpx.Response(200, json={"id": int(REPOSITORY_ID), "full_name": REPOSITORY_NAME, "private": False,
                                             "owner": {"id": OWNER_ID, "login": "NicoCipher"}})
        if method == "GET" and path == "/git/ref/" + REF_SUFFIX:
            if self.mode == "redirect":
                return httpx.Response(302, headers={"location": "https://foreign.invalid/token"})
            if self.mode == "readback-denied" and self.patches:
                return httpx.Response(503, json={})
            return httpx.Response(200, json=self.ref())
        if method == "GET" and path.startswith("/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            parent, tree = self.commits[sha]
            return httpx.Response(200, json={"sha": sha, "tree": {"sha": tree},
                "parents": [{"sha": "e" * 40 if self.mode == "wrong-parent" else parent}]})
        if method == "GET" and path.startswith("/git/trees/"):
            result = self.tree(path.rsplit("/", 1)[1])
            if self.mode == "extra-tree":
                result["tree"].append({"path": "other"})
            elif self.mode == "wrong-path":
                result["tree"][0]["path"] = "other.enc"
            elif self.mode == "truncated":
                result["truncated"] = True
            return httpx.Response(200, json=result)
        if method == "GET" and path.startswith("/git/blobs/"):
            sha = path.rsplit("/", 1)[1]
            data = self.blobs[sha]
            if self.mode == "overflow":
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      content=b"x" * (2 * 1024 * 1024 + 1))
            if self.mode == "duplicate-json":
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      content=b'{"sha":"a","sha":"b"}')
            content = base64.b64encode(data).decode()
            if self.mode == "wrong-blob":
                content = base64.b64encode(b"0" * len(data)).decode()
            return httpx.Response(200, json={"sha": sha, "size": len(data), "encoding": "base64",
                                             "content": "\n".join(content[i:i + 60] for i in range(0, len(content), 60))})
        if method == "POST" and path == "/git/blobs":
            assert set(body) == {"content", "encoding"} and body["encoding"] == "base64"
            data = base64.b64decode(body["content"], validate=True)
            sha = _git_sha("blob", data)
            self.blobs[sha] = data
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == "/git/trees":
            assert set(body) == {"tree"} and len(body["tree"]) == 1
            entry = body["tree"][0]
            assert entry == {"path": STATE_PATH, "mode": "100644", "type": "blob", "sha": entry["sha"]}
            sha = _tree_sha(entry["sha"])
            self.trees[sha] = entry["sha"]
            return httpx.Response(201, json=self.tree(sha))
        if method == "POST" and path == "/git/commits":
            assert set(body) == {"message", "tree", "parents"} and body["message"] == COMMIT_MESSAGE
            assert len(body["parents"]) == 1
            parent, tree = body["parents"][0], body["tree"]
            # Synthetic immutable commit. Real service supplies object SHA.
            sha = hashlib.sha1((parent + tree).encode(), usedforsecurity=False).hexdigest()
            self.commits[sha] = (parent, tree)
            return httpx.Response(201, json={"sha": sha, "tree": {"sha": tree},
                                             "parents": [{"sha": parent}]})
        if method == "PATCH" and path == "/git/refs/" + REF_SUFFIX:
            assert set(body) == {"sha", "force"} and body["force"] is False
            self.patches += 1
            if self.commits[body["sha"]][0] != self.head:
                return httpx.Response(422, json={"message": "synthetic non-fast-forward conflict"})
            self.head = body["sha"]
            if self.mode == "lost-patch":
                raise httpx.ReadTimeout("synthetic sensitive exception")
            return httpx.Response(200, json=self.ref())
        raise AssertionError("unexpected fake endpoint")


class IndexGitFixtureTests(unittest.TestCase):
    def run_charge(self, fixture):
        record = fixture.record()
        pin = IndexCheckpointPin(record.head, record.parent, hashlib.sha256(record.ciphertext).hexdigest())
        transport = httpx.MockTransport(fixture)
        proof = IndexJournalFixtureWriter(pin, "charge", hashlib.sha256(TOKEN.encode()).hexdigest(),
                                          transport, NOW, NOW+timedelta(minutes=1))
        plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt("headcountlabs", 2),))
        floor = ProviderFloor(NOW.date().isoformat(), NOW.strftime("%Y-%m"), 0, 0)
        with httpx.Client(transport=transport,trust_env=False) as client:
            writer = IndexGitHubJournalFixtureTransport(proof=proof,token=TOKEN,client=client,clock=lambda:NOW)
            return IndexQuotaJournal(writer).charge(pin,plan,key=KEY,now=NOW,floor=floor)

    def test_exact_charge_and_readback(self):
        fixture = GitFixture()
        result = self.run_charge(fixture)
        self.assertEqual(len(result.reservations), 1)
        self.assertFalse(result.admission_authority)
        self.assertEqual(result.checkpoint_head, fixture.head)
        self.assertEqual(fixture.patches, 1)

    def test_ambiguous_and_invalid_wire_holds(self):
        for mode in ("lost-patch", "readback-denied", "wrong-parent", "extra-tree",
                     "wrong-path", "wrong-blob", "redirect", "duplicate-json", "overflow", "truncated"):
            with self.subTest(mode=mode):
                fixture = GitFixture(mode=mode)
                with self.assertRaises(IndexJournalHeld):
                    self.run_charge(fixture)
                self.assertLessEqual(fixture.patches, 1)

    def test_real_transport_is_not_admitted(self):
        fixture = GitFixture()
        record = fixture.record()
        pin = IndexCheckpointPin(record.head, record.parent, hashlib.sha256(record.ciphertext).hexdigest())
        with httpx.Client(trust_env=False) as client:
            proof = IndexJournalFixtureWriter(pin, "charge", hashlib.sha256(TOKEN.encode()).hexdigest(),
                client._transport, NOW, NOW+timedelta(minutes=1))
            writer = IndexGitHubJournalFixtureTransport(proof=proof,token=TOKEN,client=client,clock=lambda:NOW)
            with self.assertRaises(IndexJournalHeld):
                writer.authorize_checkpoint(pin, operation="charge")


if __name__ == "__main__":
    unittest.main()


def test_v3_exact_bound_operations_use_same_mock_git_cas(monkeypatch):
    from dataclasses import replace

    import pytest
    from test_shared_index_reset_migration import JAN
    from test_shared_index_v3_slots import _admission, _setup

    from job_scout.storage.shared_index_github_fixture import (
        IndexV3JournalFixtureWriter,
        V3ChargeFixtureBinding,
        V3CooldownFixtureBinding,
        V3SettlementFixtureBinding,
    )

    checkpoint, floor = _setup(monkeypatch)
    fixture = GitFixture()
    ciphertext = seal_counter_checkpoint(
        decode_counter_checkpoint(checkpoint), key=KEY, repository_id=REPOSITORY_ID,
        ref=JOURNAL_REF, parent=fixture.parent,
    )
    blob = _git_sha("blob", ciphertext)
    tree = _tree_sha(blob)
    fixture.blobs[blob] = ciphertext
    fixture.trees[tree] = blob
    fixture.commits[fixture.head] = (fixture.parent, tree)

    plan = SlotQuotaPlan(JAN.replace(minute=0), (
        PlannedQuotaAttempt("headcountlabs", 20),
        PlannedQuotaAttempt("yubhub", 10),
        PlannedQuotaAttempt("pegel", 10),
    ))
    admission = _admission(plan, JAN)

    def transaction(operation, payload, invoke, *, old=False):
        record = fixture.record()
        pin = IndexCheckpointPin(record.head,record.parent,hashlib.sha256(record.ciphertext).hexdigest())
        transport = httpx.MockTransport(fixture)
        kwargs = ({"payload":payload} if not old else {})
        kind = IndexJournalFixtureWriter if old else IndexV3JournalFixtureWriter
        proof = kind(pin,operation,hashlib.sha256(TOKEN.encode()).hexdigest(),
                     transport,JAN,JAN+timedelta(minutes=1),**kwargs)
        with httpx.Client(transport=transport,trust_env=False) as client:
            writer=IndexGitHubJournalFixtureTransport(proof=proof,token=TOKEN,client=client,clock=lambda:JAN)
            return invoke(IndexQuotaJournal(writer),pin)

    charge_payload=V3ChargeFixtureBinding(plan,admission)
    altered=replace(admission,source_grants=tuple((source,"b"*64) for source,_ in admission.source_grants))
    with pytest.raises(IndexJournalHeld):
        transaction("v3_charge",charge_payload,lambda journal,pin:journal.charge_recurring_v3_plan(
            pin,plan,key=KEY,now=JAN,admission=altered))
    assert fixture.patches==0
    with pytest.raises(IndexJournalHeld):
        transaction("v3_charge",charge_payload,lambda journal,pin:journal.charge_recurring_v3_plan(
            pin,plan,key=KEY,now=JAN+timedelta(seconds=1),admission=admission))
    assert fixture.patches==0
    with pytest.raises(IndexJournalHeld):
        transaction("v3_charge",charge_payload,lambda journal,pin:journal.charge_recurring_v3_plan(
            pin,plan,key=KEY,now=JAN,admission=admission),old=True)
    assert fixture.patches==0
    with pytest.raises(IndexJournalHeld):
        transaction("v3_charge",charge_payload,lambda journal,pin:journal.charge_v3(
            pin,plan,key=KEY,now=JAN,admission=admission,floor=floor))
    assert fixture.patches==0

    charge,current_floor=transaction("v3_charge",charge_payload,lambda journal,pin:journal.charge_recurring_v3_plan(
        pin,plan,key=KEY,now=JAN,admission=admission))
    assert fixture.patches==1 and len(charge.reservations)==3
    receipts=((charge.reservations[1],4),)
    settle_payload=V3SettlementFixtureBinding(plan,admission,receipts,current_floor)
    with pytest.raises(IndexJournalHeld):
        transaction("v3_settle",settle_payload,lambda journal,pin:journal.settle_v3(
            pin,((charge.reservations[1],5),),key=KEY,now=JAN,floor=current_floor))
    assert fixture.patches==1
    altered_plan=SlotQuotaPlan(plan.original_hour,(
        PlannedQuotaAttempt("headcountlabs",15),
        PlannedQuotaAttempt("yubhub",10),
        PlannedQuotaAttempt("pegel",15),
    ))
    # Same overall cap and the same selected YubHub receipt, but a different
    # complete plan. The authenticated old checkpoint must rule it out.
    wrong_plan_payload=V3SettlementFixtureBinding(altered_plan,_admission(altered_plan,JAN),receipts,current_floor)
    with pytest.raises(IndexJournalHeld):
        transaction("v3_settle",wrong_plan_payload,lambda journal,pin:journal.settle_v3(
            pin,receipts,key=KEY,now=JAN,floor=current_floor))
    assert fixture.patches==1
    bad_floor=replace(current_floor,records=current_floor.records+1)
    with pytest.raises(IndexJournalHeld):
        transaction("v3_settle",settle_payload,lambda journal,pin:journal.settle_v3(
            pin,receipts,key=KEY,now=JAN,floor=bad_floor))
    assert fixture.patches==1
    settlement=transaction("v3_settle",settle_payload,lambda journal,pin:journal.settle_v3(
        pin,receipts,key=KEY,now=JAN,floor=current_floor))
    assert settlement.settled_count==1 and fixture.patches==2

    permit=charge.reservations[2]
    cooldown_payload=V3CooldownFixtureBinding(plan,admission,permit,JAN,120)
    with pytest.raises(IndexJournalHeld):
        transaction("v3_cooldown",cooldown_payload,lambda journal,pin:journal.source_cooldown_v3(
            pin,plan,permit,key=KEY,now=JAN,observed_at=JAN,retry_after_seconds=121,admission=admission))
    assert fixture.patches==2
    transaction("v3_cooldown",cooldown_payload,lambda journal,pin:journal.source_cooldown_v3(
        pin,plan,permit,key=KEY,now=JAN,observed_at=JAN,retry_after_seconds=120,admission=admission))
    assert fixture.patches==3
