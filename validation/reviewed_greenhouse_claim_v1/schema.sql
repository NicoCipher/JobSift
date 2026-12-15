-- Disposable PostgreSQL validation only. Do not install as an application migration.
CREATE ROLE jobsift_claim_lab_worker NOLOGIN NOINHERIT;
CREATE ROLE jobsift_claim_lab_legacy NOLOGIN NOINHERIT;
CREATE SCHEMA reviewed_claim_lab;
REVOKE ALL ON SCHEMA reviewed_claim_lab FROM PUBLIC;
GRANT USAGE ON SCHEMA reviewed_claim_lab TO jobsift_claim_lab_worker;

CREATE TABLE reviewed_claim_lab.slots (
    slot_id text PRIMARY KEY,
    generation text NOT NULL,
    attestation_sha text NOT NULL CHECK (attestation_sha ~ '^[0-9a-f]{64}$'),
    active_window tstzrange NOT NULL,
    logical_cap integer NOT NULL CHECK (logical_cap BETWEEN 1 AND 300),
    ordinary_reserved integer NOT NULL CHECK (ordinary_reserved >= 0),
    first_reserved integer NOT NULL CHECK (first_reserved > 0),
    CHECK (NOT isempty(active_window) AND lower_inc(active_window)
           AND NOT upper_inc(active_window) AND NOT lower_inf(active_window)
           AND NOT upper_inf(active_window)),
    CHECK (first_reserved <= LEAST(15, logical_cap / 20)),
    CHECK (ordinary_reserved + first_reserved <= logical_cap),
    EXCLUDE USING gist (active_window WITH &&)
);

CREATE TABLE reviewed_claim_lab.escrow (
    slot_id text NOT NULL REFERENCES reviewed_claim_lab.slots,
    identity text NOT NULL CHECK (identity ~ '^greenhouse:[A-Za-z0-9][A-Za-z0-9._-]{0,199}$'),
    manifest_sha text NOT NULL CHECK (manifest_sha ~ '^[0-9a-f]{64}$'),
    permit_sha text NOT NULL CHECK (permit_sha ~ '^[0-9a-f]{64}$'),
    original_expiry timestamptz NOT NULL,
    state text NOT NULL DEFAULT 'staged' CHECK (state IN ('staged', 'unknown', 'active', 'restricted')),
    consumed_at timestamptz,
    receipt uuid UNIQUE,
    PRIMARY KEY (slot_id, identity),
    CHECK ((state = 'staged') = (consumed_at IS NULL AND receipt IS NULL)),
    CHECK ((consumed_at IS NULL) = (receipt IS NULL))
);
CREATE UNIQUE INDEX escrow_exact_or_case_alias ON reviewed_claim_lab.escrow (lower(identity));

CREATE FUNCTION reviewed_claim_lab.claim(
    p_slot text, p_generation text, p_attestation text, p_identity text, p_manifest text, p_permit text
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    planned reviewed_claim_lab.slots%ROWTYPE;
    instant timestamptz;
    obtained uuid;
BEGIN
    -- Same short transaction lock as every existing cooperative discovery writer.
    PERFORM pg_advisory_xact_lock(1246971974, 1);
    SELECT * INTO planned FROM reviewed_claim_lab.slots AS s
      WHERE s.slot_id = p_slot AND s.generation = p_generation
        AND s.attestation_sha = p_attestation FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    instant := clock_timestamp();
    IF NOT planned.active_window @> instant OR EXISTS (
        SELECT 1 FROM public.source_discovery_targets AS t
        WHERE lower(t.target_identity) = lower(p_identity)
    ) OR (
        SELECT count(*) FROM reviewed_claim_lab.escrow AS e
          WHERE e.slot_id = p_slot AND e.consumed_at IS NOT NULL
    ) >= planned.first_reserved THEN
        RETURN NULL;
    END IF;

    -- Commit this result BEFORE external send. Unknown burns the allowance.
    UPDATE reviewed_claim_lab.escrow AS e
       SET state='unknown', consumed_at=instant, receipt=gen_random_uuid()
     WHERE e.slot_id=p_slot AND e.identity=p_identity AND e.manifest_sha=p_manifest
       AND e.permit_sha=p_permit AND e.original_expiry>instant AND e.state='staged'
     RETURNING e.receipt INTO obtained;
    RETURN obtained;
END
$$;

CREATE FUNCTION reviewed_claim_lab.finish(p_receipt uuid, p_outcome text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF p_outcome IS NULL OR p_outcome NOT IN ('active', 'restricted') THEN
        RETURN FALSE;
    END IF;
    UPDATE reviewed_claim_lab.escrow AS e SET state=p_outcome
      WHERE e.receipt=p_receipt AND e.state='unknown';
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION reviewed_claim_lab.claim(text, text, text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION reviewed_claim_lab.finish(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reviewed_claim_lab.claim(text, text, text, text, text, text)
    TO jobsift_claim_lab_worker;
GRANT EXECUTE ON FUNCTION reviewed_claim_lab.finish(uuid, text) TO jobsift_claim_lab_worker;
-- Simulate an ordinary preexisting writer without granting private escrow access.
GRANT SELECT, INSERT, UPDATE ON public.source_discovery_targets, public.source_discovery_evidence
    TO jobsift_claim_lab_legacy;
