"""One counted connection preserves sequential commit/rollback and fail-closed leases."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres


class FakeCursor:
    def __init__(self,raw):
        self.raw=raw
        self.rowcount=1
        self.description=[]
        self.closed=False
    def execute(self,statement,*_args):
        self.raw.info.transaction_status=2
        self.raw.events.append(statement)
        if statement=='FAIL':
            raise ValueError('synthetic driver failure')
    def fetchone(self):
        return {'ok':1}
    def close(self):
        self.closed=True


class FakeRaw:
    def __init__(self):
        self.closed=False
        self.broken=False
        self.info=SimpleNamespace(transaction_status=0)
        self.events=[]
    def cursor(self):
        return FakeCursor(self)
    def execute(self,statement):
        cur=self.cursor()
        cur.execute(statement)
        return cur
    def commit(self):
        self.events.append('commit')
        self.info.transaction_status=0
    def rollback(self):
        self.events.append('rollback')
        self.info.transaction_status=0
    def close(self):
        self.closed=True


class SequentialTests(unittest.TestCase):
    def test_one_physical_connection_idle_between_commits_and_no_reopen(self):
        for mode in ('normal','overlap','failure'):
            with self.subTest(mode=mode),patch.dict(os.environ,{'JOBSIFT_NEON_TRANSFER_GUARD':'true'},clear=True):
                raw=FakeRaw()
                physical=[]
                row_factory=lambda *_a:None
                def controlled(physical=physical,raw=raw,**kwargs):
                    physical.append(kwargs)
                    return raw
                def connect(row_factory=row_factory):
                    return connect_postgres('repository','postgresql://synthetic',row_factory=row_factory,
                                            autocommit=False,connect_timeout=5)
                session=SequentialCountedRepositorySession(controlled_connector=controlled,database_url='postgresql://synthetic',
                    row_factory=row_factory,clock=lambda:0,deadline=10,max_leases=20)
                if mode=='normal':
                    with session:
                        for _ in range(18):
                            lease=connect()
                            cur=lease.execute('operation')
                            self.assertEqual(cur.fetchone(),{'ok':1})
                            lease.commit()
                            self.assertEqual(raw.info.transaction_status,0)
                            lease.close()
                        self.assertFalse(raw.closed)
                    self.assertEqual(raw.events.count('commit'),18)
                else:
                    with self.assertRaises(NeonTransferAdmissionHeld),session:
                        first=connect()
                        if mode=='overlap':
                            with self.assertRaises(NeonTransferAdmissionHeld):
                                connect()
                        else:
                            with self.assertRaises(ValueError):
                                first.execute('FAIL')
                            first.rollback()
                            first.close()
                            self.assertIn('rollback',raw.events)
                        with self.assertRaises(NeonTransferAdmissionHeld):
                            connect()
                self.assertEqual(len(physical),1)
                self.assertTrue(raw.closed)
