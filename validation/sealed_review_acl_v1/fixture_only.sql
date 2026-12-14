-- Local disposable rehearsal. Not a deployed role or schema migration.
CREATE SCHEMA validation_review_acl;
REVOKE ALL ON SCHEMA validation_review_acl FROM PUBLIC;

CREATE TABLE validation_review_acl.delegation (
    request_id text PRIMARY KEY,
    control_id text NOT NULL,
    attempt_id text NOT NULL,
    issuer_login name NOT NULL,
    preparer_login name NOT NULL,
    endorsed_at timestamptz
);

CREATE FUNCTION public.validation_fixture_endorse(req text, control text, attempt text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    UPDATE validation_review_acl.delegation
    SET endorsed_at = coalesce(endorsed_at, statement_timestamp())
    WHERE request_id=req AND control_id=control AND attempt_id=attempt AND issuer_login=session_user;
    RETURN FOUND;
END
$$;

CREATE FUNCTION public.validation_fixture_blind_admission(req text, control text, attempt text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM validation_review_acl.delegation
        WHERE request_id=req AND control_id=control AND attempt_id=attempt
          AND preparer_login=session_user AND endorsed_at IS NOT NULL
    )
$$;

REVOKE ALL ON FUNCTION public.validation_fixture_endorse(text,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.validation_fixture_blind_admission(text,text,text) FROM PUBLIC;
