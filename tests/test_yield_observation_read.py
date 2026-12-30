"""Real disposable planner observation/membership read-volume regression."""
from __future__ import annotations

import socket
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from job_scout.domain.models import Job, RemoteStatus, SearchBrief
from job_scout.inventory_refresh import yield_aware_registry
from job_scout.normalization.core import content_fingerprint
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget, sha256_json
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.yield_scheduling import load_target_yield_state

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


def target(i):
    source = "greenhouse" if i % 2 == 0 else "ashby"
    board = f"synthetic-yield-{i:03}"
    return ProductionTarget(target_identity=f"{source}:{board}", source=source,
                            coordinates={"board": board}, company_hint=f"Synthetic employer {i}")


def registry(targets):
    ordered = sorted(targets, key=lambda t: t.target_identity)
    return ProductionSourceRegistry(
        registry_id="synthetic-yield", target_universe_git_blob_sha="a"*40,
        health_manifest_sha256="b"*64, health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source=dict(sorted(Counter(t.source for t in ordered).items())),
        targets=ordered,
    )


def job(t, i, *, country="United States", title="Software Engineer", hours=2, remote=RemoteStatus.REMOTE):
    jid = f"{t.coordinates['board']}-{i}"
    posted = NOW - timedelta(hours=hours)
    description = f"{title} synthetic role"
    return Job(
        id=jid, source=t.source, source_job_id=jid, source_board_id=t.coordinates["board"],
        title=title, company=t.company_hint, employer_id=t.coordinates["board"],
        description_text=description, job_url=f"https://example.invalid/{jid}",
        canonical_url=f"https://example.invalid/{jid}", country=country,
        eligible_countries={country}, location_text=f"{country} remote", remote_status=remote,
        posted_at=posted, discovered_at=posted, last_seen_at=posted,
        content_fingerprint=content_fingerprint(title=title, description=description,
                                               location=f"{country} remote", employment_type=None),
    )


def brief(region):
    return SearchBrief.model_validate({
        "client_id": f"synthetic-{region}", "target_roles": ["Software Engineer"],
        "target_market": {"countries": [region], "intent": "must"},
        "work_mode": {"modes": ["remote"], "intent":"must"},
    })


def cells(rows):
    return sum(len(str(v).encode("utf-8")) for row in rows for v in row if v is not None)


class RecordedCursor:
    def __init__(self, cursor, metrics):
        self.cursor,self.metrics=cursor,metrics

    def fetchall(self):
        rows=self.cursor.fetchall()
        self.metrics["rows"]+=len(rows)
        self.metrics["bytes"]+=cells(rows)
        return rows

    def __getattr__(self,name):
        return getattr(self.cursor,name)


class RecordedConnection:
    def __init__(self, inner, totals):
        self.inner,self.totals=inner,totals

    def execute(self, sql, params=()):
        cur=self.inner.execute(sql,params)
        if sql.startswith("SELECT run_id,target_identity,source,completed_at"):
            key="observation"
        elif sql.startswith("SELECT o.run_id,o.target_identity,o.source,o.completed_at"):
            key="membership"
        elif sql.startswith("SELECT j.id,j.payload_json "):
            key="payload"
        else:
            return cur
        metrics=self.totals[key]
        metrics["queries"]+=1
        metrics["parameter_bytes"]+=cells([params])
        return RecordedCursor(cur,metrics)

    def __getattr__(self,name):
        return getattr(self.inner,name)


class YieldRead(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(socket,"socket",side_effect=AssertionError("network denied")).start()
        patch.object(socket,"getaddrinfo",side_effect=AssertionError("DNS denied")).start()
        self.repo=SQLiteRepository(Path(self.temp.name)/"yield.sqlite")
        self.store=InventoryRunStore(self.repo)

    def persist(self, name, targets, memberships, at, *, status_map=None, source_map=None):
        status_map=status_map or {}
        source_map=source_map or {}
        self.store.create(run_id=name,plan_id="synthetic",started_at=at)
        values=[(t.target_identity,item) for t in targets for item in memberships.get(t.target_identity,[])]
        self.store.persist_jobs_and_finish(run_id=name,jobs=[item for _,item in values],
            memberships=values,
            target_observations=[(t.target_identity,source_map.get(t.target_identity,t.source),
                status_map.get(t.target_identity,"success"),at,at,100,
                len(memberships.get(t.target_identity,[])),len(memberships.get(t.target_identity,[])),
                len(memberships.get(t.target_identity,[])),len(memberships.get(t.target_identity,[])))
                for t in targets],status="success",completed_at=at)

    def capture(self, reg, briefs):
        totals={k:{"queries":0,"rows":0,"bytes":0,"parameter_bytes":0}
                for k in ("observation","membership","payload")}
        actual=self.repo.connect
        @contextmanager
        def connect():
            with actual() as inner:
                yield RecordedConnection(inner,totals)
        with patch.object(self.repo,"connect",connect):
            state=load_target_yield_state(self.repo,reg,briefs,now=NOW+timedelta(hours=1))
        return state,totals

    def snapshot_tables(self):
        with self.repo.connect() as c:
            return {table:[tuple(row) for row in c.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()]
                    for table in ("jobs","inventory_run_jobs","inventory_target_observations",
                                  "group_deliveries","exports")}

    def test_mixed_freshness_revisit_region_and_failures(self):
        approved=[target(i) for i in range(8)]
        unapproved=target(99)
        a,b,empty,partial,failed,wrong_source,old_only,no_region=approved
        a_jobs=[job(a,0),job(a,1,title="Accountant"),job(a,2,hours=30),
                job(a,3,hours=24),job(a,4,hours=-1/12)]
        b_jobs=[job(b,0,country="Germany"),job(b,1,country="India"),
                job(b,2,country="Germany",remote=RemoteStatus.ONSITE)]
        memberships={a.target_identity:a_jobs,b.target_identity:b_jobs,
            failed.target_identity:[job(failed,0)],wrong_source.target_identity:[job(wrong_source,0)],
            old_only.target_identity:[job(old_only,0,hours=80)],
            no_region.target_identity:[job(no_region,0,country="India")],
            unapproved.target_identity:[job(unapproved,0)]}
        self.persist("old",approved+[unapproved],memberships,NOW,
                     status_map={partial.target_identity:"partial",failed.target_identity:"failure"},
                     source_map={wrong_source.target_identity:"lever"})
        newer={a.target_identity:a_jobs+[job(a,5)],b.target_identity:b_jobs}
        self.persist("new",approved,newer,NOW+timedelta(minutes=30),
                     status_map={partial.target_identity:"partial",failed.target_identity:"failure"},
                     source_map={wrong_source.target_identity:"lever"})
        reg=registry(approved)
        before=self.snapshot_tables()
        signals,metrics=self.capture(reg,[brief("United States"),brief("Germany")])
        self.assertEqual(self.snapshot_tables(),before)
        self.assertEqual(signals[empty.target_identity].observations,2)
        self.assertEqual(signals[empty.target_identity].fresh_jobs,0)
        self.assertEqual(signals[partial.target_identity].observations,2)
        self.assertEqual(signals[failed.target_identity].observations,0)
        self.assertEqual(signals[wrong_source.target_identity].observations,0)
        self.assertEqual(signals[old_only.target_identity].fresh_jobs,0)
        self.assertEqual(signals[no_region.target_identity].eligible_fresh_jobs,0)
        self.assertEqual(signals[a.target_identity].observations,2)
        self.assertEqual(signals[a.target_identity].fresh_jobs,5)
        self.assertNotIn(unapproved.target_identity,signals)
        selection={t.target_identity:{"last_observed_at":None,
                                    "first_discovered_at":NOW.isoformat()} for t in approved}
        selected,counts=yield_aware_registry(reg,cohort=1,fairness_limits={"greenhouse":1,"ashby":1},
                    selection_state=selection,yield_state=signals,extra_budget=3)
        value={"signals":{k:v.model_dump(mode="json") for k,v in signals.items()},
               "selected":selected.model_dump(mode="json"),"counts":counts}
        self.assertEqual(sha256_json(value),
                         "f672df9f50e68cdf28937920765ab3861ffef20a543ff752408cdd5a00022f01")
        self.assertEqual(metrics["observation"]["queries"],0)
        self.assertEqual(metrics["payload"],{"queries":1,"rows":13,"bytes":12353,"parameter_bytes":25})
        self.assertLess(metrics["membership"]["bytes"],930+1779)
        print("mixed",sha256_json(value),metrics)

    def test_varied_membership_cardinality(self):
        targets=[target(i) for i in range(12)]
        reg=registry(targets)
        for index,count in enumerate((0,1,30)):
            with self.subTest(membership_count=count):
                # Use a new disposable database for each workload so raw counts
                # and lookback membership cardinality remain exact.
                self.repo=SQLiteRepository(Path(self.temp.name)/f"cardinality-{index}.sqlite")
                self.store=InventoryRunStore(self.repo)
                values={t.target_identity:[job(t,i) for i in range(count)] for t in targets}
                self.persist("first",targets,values,NOW)
                self.persist("second",targets,values,NOW+timedelta(minutes=30))
                signals,metrics=self.capture(reg,[])
                self.assertTrue(all(s.observations==2 for s in signals.values()))
                self.assertTrue(all(s.fresh_jobs==count for s in signals.values()))
                digest=sha256_json({k:v.model_dump(mode="json") for k,v in signals.items()})
                expected={
                    0:("d6ea4336a8e6907e549657c3686675eb76af5ba165c11fd84a6825b9d9ccc06e",1572,0,0),
                    1:("39f6bdc7118cb4158e14452a66ae634fd5b716730e85a3077c11a27795e7512d",2076,12,11492),
                    30:("a3f5be5943ea7689861733073df22598c41ebbde7dd480a711780366ae889220",62760,360,345960),
                }
                before_digest,member_bytes,payload_count,payload_bytes=expected[count]
                self.assertEqual(digest,before_digest)
                self.assertEqual(metrics["observation"]["queries"],0)
                self.assertEqual(metrics["membership"]["queries"],1)
                self.assertEqual(metrics["membership"]["rows"],24*max(1,count))
                self.assertEqual(metrics["membership"]["bytes"],member_bytes)
                self.assertEqual(metrics["membership"]["parameter_bytes"],25)
                self.assertEqual(metrics["payload"],{"queries":1,"rows":payload_count,
                                                     "bytes":payload_bytes,"parameter_bytes":25})
                print("cardinality",count,digest,metrics)

    def test_malformed_unapproved_payload_still_fails(self):
        approved,unapproved=target(0),target(99)
        unknown=job(unapproved,0)
        self.persist("old",[approved,unapproved],{unapproved.target_identity:[unknown]},NOW)
        with self.repo.connect() as c:
            c.execute("UPDATE jobs SET payload_json=? WHERE id=?",("invalid-json",unknown.id))
        with self.assertRaises(ValidationError):
            self.capture(registry([approved]),[brief("United States")])
