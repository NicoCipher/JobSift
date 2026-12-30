"""Reuse one counted native PostgreSQL session for sequential repository transactions.

A trusted hosted launcher must already have atomically consumed a transfer
reservation and supplied the controlled native connector. This wrapper never
opens a raw driver, grants authority, retries, or changes the existing repository
transaction boundaries. Closing a logical handle releases only an idle native
session; any ambiguous transport or overlap permanently holds the operation.
"""
from __future__ import annotations

import threading

from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, guarded_postgres_scope


def _hold():
    raise NeonTransferAdmissionHeld('counted repository session held') from None


class _Cursor:
    def __init__(self, lease, cursor):
        self._lease=lease
        self._cursor=cursor

    def _call(self,name,*args):
        self._lease._check()
        try:
            return getattr(self._cursor,name)(*args)
        except Exception:
            self._lease._owner._failed=True
            raise

    def execute(self,*args):
        self._call('execute',*args)
        return self

    def executemany(self,*args):
        self._call('executemany',*args)
        return self

    def fetchone(self):
        return self._call('fetchone')

    def fetchall(self):
        return self._call('fetchall')

    @property
    def rowcount(self):
        self._lease._check()
        return self._cursor.rowcount

    @property
    def description(self):
        self._lease._check()
        return self._cursor.description

    def __iter__(self):
        return self

    def __next__(self):
        self._lease._check()
        try:
            return next(self._cursor)
        except StopIteration:
            raise
        except Exception:
            self._lease._owner._failed=True
            raise


class _Lease:
    def __init__(self,owner):
        self._owner=owner
        self._closed=False
        self._cursors=[]

    def _check(self,*,cleanup=False):
        if (self._closed or not self._owner._same_thread() or self._owner._lease is not self
                or not self._owner._active or (not cleanup and (self._owner._failed or self._owner._expired()))):
            self._owner._failed=True
            _hold()

    def _call(self,name,*args,cleanup=False):
        self._check(cleanup=cleanup)
        try:
            return getattr(self._owner._raw,name)(*args)
        except Exception:
            self._owner._failed=True
            raise

    def cursor(self):
        raw=self._call('cursor')
        self._cursors.append(raw)
        return _Cursor(self,raw)

    def execute(self,*args):
        raw=self._call('execute',*args)
        self._cursors.append(raw)
        return _Cursor(self,raw)

    def commit(self):
        self._call('commit')
        if not self._owner._idle():
            self._owner._failed=True
            _hold()

    def rollback(self):
        # On an error the outer repository still needs to attempt rollback;
        # it does not restore authority or permit another logical lease.
        self._call('rollback',cleanup=True)
        if not self._owner._idle():
            self._owner._failed=True
            _hold()

    def close(self):
        if self._closed:
            return
        self._check(cleanup=True)
        self._closed=True
        try:
            for cursor in self._cursors:
                cursor.close()
            if not self._owner._idle():
                self._owner._failed=True
        except Exception:  # noqa: BLE001 -- unknown cleanup is terminal, no raw secret/error.
            self._owner._failed=True
        finally:
            self._owner._lease=None


class SequentialCountedRepositorySession:
    """One counted physical connection; multiple bounded logical leases.

    The callable is not a grant. Only use it inside the existing guarded
    Postgres scope after independent durable reservation and exact DSN/driver
    binding. The protected controller retains the aggregate byte counter.
    """
    def __init__(self,*,controlled_connector,database_url,row_factory,clock,deadline,max_leases):
        if (not callable(controlled_connector) or type(database_url) is not str or not database_url
                or not callable(row_factory) or not callable(clock) or not deadline>clock()
                or type(max_leases) is not int or not 1<=max_leases<=64):
            _hold()
        self._controlled=controlled_connector
        self._database_url=database_url
        self._row_factory=row_factory
        self._clock=clock
        self._deadline=deadline
        self._max_leases=max_leases
        self._leases=0
        self._thread=threading.get_ident()
        self._raw=None
        self._lease=None
        self._failed=False
        self._active=False
        self._used=False
        self._guard=None

    def _same_thread(self):
        return threading.get_ident()==self._thread

    def _expired(self):
        return self._clock()>=self._deadline

    def _idle(self):
        try:
            # Native psycopg/libpq TransactionStatus.IDLE = 0. Broken or
            # non-idle connection must not be reused across commit boundaries.
            return self._raw is not None and self._raw.closed is False and self._raw.broken is False and int(self._raw.info.transaction_status)==0
        except Exception:  # noqa: BLE001 -- ambiguous native session state means held.
            return False

    def __enter__(self):
        if self._used or not self._same_thread() or self._expired():
            _hold()
        self._used=True
        self._active=True
        self._guard=guarded_postgres_scope(self)
        try:
            self._guard.__enter__()
        except Exception:  # noqa: BLE001 -- nested guard cannot borrow authority.
            self._active=False
            _hold()
        return self

    def __call__(self,*,site,database_url,**kwargs):
        if (not self._active or self._failed or not self._same_thread() or self._expired()
                or self._lease is not None or self._leases>=self._max_leases or site!='repository'
                or database_url!=self._database_url or set(kwargs)!={'row_factory','autocommit','connect_timeout'}
                or kwargs['row_factory'] is not self._row_factory or kwargs['autocommit'] is not False
                or type(kwargs['connect_timeout']) is not int or kwargs['connect_timeout']!=5):
            self._failed=True
            _hold()
        self._leases+=1
        if self._raw is None:
            try:
                self._raw=self._controlled(site=site,database_url=database_url,**kwargs)
            except Exception:  # noqa: BLE001 -- one physical attempt; no reconnect.
                self._failed=True
                _hold()
        if not self._idle():
            self._failed=True
            _hold()
        self._lease=_Lease(self)
        return self._lease

    def __exit__(self,exc_type,exc,tb):
        try:
            if self._lease is not None or self._raw is not None and not self._idle():
                self._failed=True
            if self._raw is not None:
                try:
                    self._raw.close()
                except Exception:  # noqa: BLE001 -- lost close acknowledgment holds.
                    self._failed=True
        finally:
            self._active=False
            if self._guard is not None:
                self._guard.__exit__(exc_type,exc,tb)
        # Never mask an original application exception with cleanup.
        if exc_type is None and self._failed:
            _hold()
        return False
