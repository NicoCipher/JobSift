-- Disposable proof only. Never run against a hosted database.
-- Inspect only catalog facts and synthetic authority objects; return no names.
WITH scope AS (
    SELECT %s::name AS intended_login,
           c.oid AS sealed_table, n.oid AS sealed_schema,
           issuer.oid AS issuer_call, preparer.oid AS prepare_call
    FROM pg_namespace n
    JOIN pg_class c ON c.relnamespace=n.oid AND c.relname='delegation' AND c.relkind='r'
    JOIN pg_proc issuer ON issuer.pronamespace=n.oid AND issuer.proname='endorse'
                         AND issuer.pronargs=0 AND issuer.prokind='f'
    JOIN pg_proc preparer ON preparer.pronamespace=n.oid AND preparer.proname='check_endorsement'
                           AND preparer.pronargs=0 AND preparer.prokind='f'
    WHERE n.nspname='review_scope'
), reach AS (
    -- Conservative even for NOINHERIT/SET-only memberships and future pooled reuse.
    SELECT r.oid, r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR
        r.rolreplication OR r.rolbypassrls OR r.rolname IN (
          'pg_read_all_data', 'pg_write_all_data', 'pg_read_server_files',
          'pg_write_server_files', 'pg_execute_server_program'
        ) AS privileged
    FROM pg_roles r
    WHERE pg_has_role(session_user, r.oid, 'MEMBER')
       OR pg_has_role(current_user, r.oid, 'MEMBER')
), obj AS (
    SELECT c.relowner, n.nspowner,
           (SELECT p.proowner FROM pg_proc p WHERE p.oid = s.issuer_call) AS issuer_owner,
           (SELECT p.proowner FROM pg_proc p WHERE p.oid = s.prepare_call) AS prepare_owner
      FROM scope s
      JOIN pg_class c ON c.oid = s.sealed_table
      JOIN pg_namespace n ON n.oid = s.sealed_schema AND n.oid = c.relnamespace
)
SELECT coalesce(session_user = intended_login AND current_user = intended_login, false) AS exact_login,
       NOT EXISTS (SELECT FROM reach WHERE privileged) AS no_powerful_membership,
       NOT EXISTS (
         SELECT FROM reach r CROSS JOIN obj o
         WHERE r.oid IN (o.relowner, o.nspowner, o.issuer_owner, o.prepare_owner)
       ) AS no_object_ownership,
       NOT EXISTS (
         SELECT FROM reach r
         WHERE has_table_privilege(r.oid, s.sealed_table, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
            OR has_schema_privilege(r.oid, s.sealed_schema, 'CREATE')
            OR EXISTS (
                SELECT FROM pg_attribute a
                WHERE a.attrelid=s.sealed_table AND a.attnum>0 AND NOT a.attisdropped
                  AND has_column_privilege(r.oid, s.sealed_table, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES')
            )
       ) AS no_direct_access,
       NOT EXISTS (
         SELECT FROM reach r WHERE has_function_privilege(r.oid, s.issuer_call, 'EXECUTE')
       ) AS may_not_endorse,
       has_schema_privilege(current_user, s.sealed_schema, 'USAGE')
       AND has_function_privilege(current_user, s.prepare_call, 'EXECUTE') AS can_check,
       current_setting('transaction_read_only') = 'on' AS read_only_probe
FROM scope s CROSS JOIN obj;
