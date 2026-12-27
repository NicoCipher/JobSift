"""Offline SQL predicate rehearsal; PostgreSQL wire/runtime is not claimed."""
import json
import sqlite3
import unittest

from job_scout.canonical_profile_readonly import _PROFILE_SQL
from job_scout.storage.postgres import translate_sql


class LegacyLayoutTests(unittest.TestCase):
    def query(self, fields, values, *, managed=False, wrong_physical=False, duplicate=False):
        # Execute the actual query structure on disposable SQLite. Translate
        # only PostgreSQL composite/JSONB primitives; keys and predicates
        # retain their exact semantics, including absent vs explicit null.
        with sqlite3.connect(':memory:') as connection:
            connection.execute("ATTACH DATABASE ':memory:' AS public")
            connection.execute('CREATE TABLE public.client_delivery_profiles(client_id TEXT,destination_id TEXT,status TEXT,delivery_mode TEXT,daily_quota INT)')
            connection.execute('CREATE TABLE public.client_sheet_destinations(client_id TEXT,destination_id TEXT,spreadsheet_id TEXT,sheet_id INT,status TEXT' + ''.join(',' + f + ' TEXT' for f in fields) + ')')
            connection.execute('CREATE TABLE public.operator_clients(client_id TEXT,destination_id TEXT,display_name TEXT,destination_name TEXT)')
            connection.execute("INSERT INTO public.client_delivery_profiles VALUES ('fixture','dest','active','review',1)")
            connection.execute('INSERT INTO public.client_sheet_destinations VALUES (' + ','.join('?' for _ in range(5+len(fields))) + ')',('fixture','dest','sheet',17 if not wrong_physical else 18,'ready',*values))
            if duplicate:
                connection.execute('INSERT INTO public.client_delivery_profiles SELECT * FROM public.client_delivery_profiles')
            if managed:
                connection.execute("INSERT INTO public.operator_clients VALUES('fixture','dest','Fixture','Destination')")
            connection.create_function('fixture_jsonb_exists',2,lambda value,key: int(key in json.loads(value)))
            rowkeys = ['client_id','destination_id','spreadsheet_id','sheet_id','status',*fields]
            row_json = 'json_object(' + ','.join(f"'{key}',d.{key}" for key in rowkeys) + ')'
            sql = _PROFILE_SQL.replace('pg_catalog.to_jsonb(d)',row_json).replace('pg_catalog.jsonb_exists','fixture_jsonb_exists').replace("'null'::jsonb","'null'")
            return connection.execute(sql,('fixture','dest','sheet',17)).fetchall()

    def test_exact_predicate_current_and_legacy_layouts(self):
        cases = (
            ((),(),False,1),
            ((),(),True,0),
            (('purpose',),('verified',),False,0),
            (('preview_of_destination_id',),(None,),False,0),
            (('purpose','preview_of_destination_id'),('verified',None),False,1),
            (('purpose','preview_of_destination_id'),('verified',None),True,1),
            (('purpose','preview_of_destination_id'),('needs_review','parent'),False,0),
            (('purpose','preview_of_destination_id'),('verified','parent'),False,0),
            (('purpose','preview_of_destination_id'),(None,None),False,0),
            (('purpose','preview_of_destination_id'),('unknown',None),False,0),
        )
        for fields, values, managed, count in cases:
            with self.subTest(fields=fields,values=values,managed=managed):
                self.assertEqual(len(self.query(fields,values,managed=managed)),count)
        self.assertEqual(len(self.query((),(),wrong_physical=True)),0)
        self.assertEqual(len(self.query((),(),duplicate=True)),2)

    def test_native_wrapper_keeps_exact_four_placeholders(self):
        sql, params = translate_sql(_PROFILE_SQL)
        self.assertIsNone(params)
        self.assertEqual(sql.count('%s'),4)
        self.assertNotIn('d.purpose',sql)
        self.assertNotIn('d.preview_of_destination_id',sql)
        self.assertIn('pg_catalog.jsonb_exists',sql)
        self.assertIn('LIMIT 2',sql)
        self.assertIn('o.client_id IS NULL',sql)
