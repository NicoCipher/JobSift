-- Additional disposable fixture, never a deployed migration or role setup.
CREATE SCHEMA validation_sealed_review;
REVOKE ALL ON SCHEMA validation_sealed_review FROM PUBLIC;

CREATE TABLE validation_sealed_review.cutover_marker (
    client_id text NOT NULL,
    destination_id text NOT NULL,
    cutover_id text NOT NULL UNIQUE,
    profile_epoch text NOT NULL,
    cutoff text NOT NULL,
    PRIMARY KEY(client_id, destination_id)
);

CREATE TABLE validation_sealed_review.authorization (
    request_id text PRIMARY KEY,
    attempt_id text NOT NULL UNIQUE,
    reference_id text NOT NULL UNIQUE,
    reference_sha text NOT NULL,
    request_sha text NOT NULL,
    report_sha text NOT NULL,
    artifact_sha text NOT NULL UNIQUE,
    run_id text NOT NULL UNIQUE,
    client_id text NOT NULL,
    destination_id text NOT NULL,
    cutover_id text NOT NULL,
    profile_epoch text NOT NULL,
    control_id text NOT NULL,
    approved_batch_request text NOT NULL,
    batch_id text,
    generation_id text,
    CHECK ((batch_id IS NULL) = (generation_id IS NULL)),
    UNIQUE(client_id, destination_id, profile_epoch)
);

CREATE TABLE validation_sealed_review.permit (
    backend_pid integer NOT NULL,
    txid bigint NOT NULL,
    client_id text NOT NULL,
    destination text NOT NULL,
    exact_request text NOT NULL,
    PRIMARY KEY (backend_pid, txid)
);

CREATE OR REPLACE FUNCTION public.validation_profile_fence_review_insert(row_to_check public.daily_batches)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    WITH taken AS (
        DELETE FROM validation_sealed_review.permit
        WHERE backend_pid = pg_backend_pid() AND txid = txid_current()
          AND client_id = row_to_check.client_id AND destination = row_to_check.destination
          AND exact_request = row_to_check.request_json
          AND row_to_check.status = 'prepared' AND row_to_check.generation_id IS NOT NULL
          AND row_to_check.export_before_sha256 IS NULL
          AND row_to_check.export_after_sha256 IS NULL
          AND row_to_check.request_json::jsonb -> 'include_needs_review' = 'true'::jsonb
        RETURNING 1
    )
    SELECT EXISTS (SELECT 1 FROM taken)
$$;
REVOKE ALL ON FUNCTION public.validation_profile_fence_review_insert(public.daily_batches) FROM PUBLIC;
