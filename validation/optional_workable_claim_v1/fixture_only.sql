-- Disposable PostgreSQL only. No production schema, grants, or runtime imports.
CREATE SCHEMA validation_optional_claim;
REVOKE ALL ON SCHEMA validation_optional_claim FROM PUBLIC;

CREATE TABLE validation_optional_claim.authority (
    cohort bigint PRIMARY KEY CHECK (cohort >= 0),
    core_run_id text UNIQUE NOT NULL REFERENCES public.inventory_runs(run_id),
    artifact_sha text UNIQUE NOT NULL CHECK (artifact_sha ~ '^[a-f0-9]{64}$'),
    reference_sha text UNIQUE NOT NULL CHECK (reference_sha ~ '^[a-f0-9]{64}$'),
    core_plan text NOT NULL,
    core_started timestamptz NOT NULL,
    core_persisted timestamptz NOT NULL CHECK (core_persisted >= core_started),
    core_targets text[] NOT NULL CHECK (cardinality(core_targets) > 0),
    core_members int NOT NULL CHECK (core_members > 0),
    board text NOT NULL CHECK (board IN ('flosum','lawnstarter','methods','moneyfarm')),
    worker_login name NOT NULL,
    available_until timestamptz NOT NULL
);

CREATE TABLE validation_optional_claim.attempt (
    cohort bigint PRIMARY KEY REFERENCES validation_optional_claim.authority(cohort),
    token uuid UNIQUE NOT NULL,
    reserved_at timestamptz NOT NULL,
    completed_run_id text UNIQUE REFERENCES public.inventory_runs(run_id)
);

CREATE FUNCTION public.validation_claim_workable(
    requested_cohort bigint, requested_core text, requested_reference text
) RETURNS TABLE (token uuid, board text, reserved_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    scope validation_optional_claim.authority%ROWTYPE;
BEGIN
    SELECT * INTO scope FROM validation_optional_claim.authority a
      WHERE a.cohort=requested_cohort AND a.core_run_id=requested_core
        AND a.reference_sha=requested_reference AND a.worker_login=session_user
        AND a.available_until>clock_timestamp()
      FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;

    PERFORM 1 FROM public.inventory_runs r
      WHERE r.run_id=scope.core_run_id AND r.status='success' AND r.plan_id=scope.core_plan
        AND r.started_at::timestamptz=scope.core_started
        AND r.completed_at::timestamptz=scope.core_persisted AND r.membership_count=scope.core_members
      FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;
    -- Keep this exact receipt and its current evidence stable through the claim.
    PERFORM 1 FROM public.inventory_target_observations o
      WHERE o.run_id=scope.core_run_id FOR SHARE;
    PERFORM 1 FROM public.inventory_run_jobs m WHERE m.run_id=scope.core_run_id FOR SHARE;
    IF (
        SELECT array_agg(o.target_identity ORDER BY o.target_identity)
        FROM public.inventory_target_observations o WHERE o.run_id=scope.core_run_id
    ) IS DISTINCT FROM scope.core_targets OR EXISTS (
        SELECT 1 FROM public.inventory_target_observations o WHERE o.run_id=scope.core_run_id
        AND (o.status<>'success' OR o.started_at::timestamptz<scope.core_started
             OR o.completed_at::timestamptz>scope.core_persisted)
    ) OR (
        SELECT count(*) FROM public.inventory_run_jobs m WHERE m.run_id=scope.core_run_id
    ) <> scope.core_members THEN RETURN; END IF;

    RETURN QUERY
    INSERT INTO validation_optional_claim.attempt AS claimed (cohort,token,reserved_at)
    SELECT scope.cohort,gen_random_uuid(),stamp.captured_at
    FROM (SELECT clock_timestamp() AS captured_at) stamp
    WHERE stamp.captured_at < scope.available_until
    ON CONFLICT (cohort) DO NOTHING
    RETURNING claimed.token,scope.board,claimed.reserved_at;
END
$$;

CREATE FUNCTION public.validation_complete_workable(
    requested_token uuid, optional_run text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    scope validation_optional_claim.authority%ROWTYPE;
    attempt validation_optional_claim.attempt%ROWTYPE;
BEGIN
    IF requested_token IS NULL OR optional_run IS NULL
       OR length(optional_run) NOT BETWEEN 1 AND 100
    THEN RETURN false; END IF;
    SELECT a.* INTO scope
    FROM validation_optional_claim.authority a JOIN validation_optional_claim.attempt t USING(cohort)
    WHERE t.token=requested_token AND a.worker_login=session_user;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT * INTO attempt FROM validation_optional_claim.attempt t
      WHERE t.token=requested_token FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    IF attempt.completed_run_id IS NOT NULL THEN
        RETURN attempt.completed_run_id=optional_run;
    END IF;

    PERFORM 1 FROM public.inventory_runs r WHERE r.run_id=optional_run FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.inventory_target_observations o WHERE o.run_id=optional_run FOR SHARE;
    PERFORM 1 FROM public.inventory_run_jobs m WHERE m.run_id=optional_run FOR SHARE;

    IF NOT EXISTS (
        SELECT 1 FROM public.inventory_runs r JOIN public.inventory_target_observations o
          ON o.run_id=r.run_id
        WHERE r.run_id=optional_run AND r.status='success'
          AND r.plan_id='workable-reserved-'||scope.cohort||'-'||attempt.token
          AND r.started_at::timestamptz>=attempt.reserved_at
          AND r.completed_at::timestamptz>=r.started_at::timestamptz
          AND r.completed_at::timestamptz<=clock_timestamp()
          AND o.source='workable' AND o.status='success'
          AND o.target_identity='workable:'||scope.board
          AND o.started_at::timestamptz>=r.started_at::timestamptz
          AND o.completed_at::timestamptz<=r.completed_at::timestamptz
          AND (SELECT count(*) FROM public.inventory_target_observations x WHERE x.run_id=r.run_id)=1
          AND (SELECT count(*) FROM public.inventory_run_jobs m WHERE m.run_id=r.run_id)=r.membership_count
          AND NOT EXISTS (SELECT 1 FROM public.inventory_run_jobs m WHERE m.run_id=r.run_id
              AND m.target_identity<>o.target_identity)
    ) THEN RETURN false; END IF;

    UPDATE validation_optional_claim.attempt t
      SET completed_run_id=optional_run WHERE t.token=requested_token;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION public.validation_claim_workable(bigint,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.validation_complete_workable(uuid,text) FROM PUBLIC;
