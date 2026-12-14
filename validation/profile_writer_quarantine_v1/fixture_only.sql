-- Disposable PostgreSQL CI only. Do not execute on a deployed database.
ALTER TABLE public.client_delivery_profiles
    ADD COLUMN validation_writer_quarantine boolean NOT NULL DEFAULT false;

-- Match the legacy Python quote(tab, safe='') representation exactly.
CREATE FUNCTION public.validation_profile_fence_uri_component(value text)
RETURNS text LANGUAGE sql STRICT IMMUTABLE SET search_path = pg_catalog AS $$
    SELECT coalesce(string_agg(
        CASE WHEN byte_value BETWEEN 65 AND 90 OR byte_value BETWEEN 97 AND 122
               OR byte_value BETWEEN 48 AND 57 OR byte_value IN (45, 46, 95, 126)
             THEN chr(byte_value)
             ELSE '%' || upper(lpad(to_hex(byte_value), 2, '0'))
        END, '' ORDER BY ix
    ), '')
    FROM (
        SELECT ix, get_byte(bytes, ix) AS byte_value
        FROM (SELECT convert_to(value, 'UTF8') AS bytes) AS input
        CROSS JOIN LATERAL generate_series(0, octet_length(bytes) - 1) AS series(ix)
    ) AS octets
$$;

CREATE FUNCTION public.validation_profile_fence_held(owner_id text, uri text)
RETURNS boolean LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog AS $$
DECLARE held boolean;
BEGIN
    -- Lock the already-existing profile row, not just a newly inserted marker.
    -- A writer on an earlier REPEATABLE READ snapshot then either sees the new
    -- marker or gets a serialization failure; it cannot use the old false bit.
    FOR held IN
        SELECT p.validation_writer_quarantine
        FROM public.client_delivery_profiles AS p
        JOIN public.client_sheet_destinations AS d USING (client_id, destination_id)
        WHERE p.client_id = owner_id
          AND (uri = 'client-sheet://' || p.destination_id
            OR uri = 'gsheet://' || d.spreadsheet_id || '/'
                || public.validation_profile_fence_uri_component(d.tab_name))
        ORDER BY p.destination_id
        FOR SHARE OF p, d
    LOOP
        IF held THEN
            RETURN true;
        END IF;
    END LOOP;
    RETURN false;
END
$$;

-- Always closed in this fixture. A separate disposable integration test may
-- replace only this hook with an exact, one-transaction INSERT capability.
CREATE FUNCTION public.validation_profile_fence_review_insert(row_to_check public.daily_batches)
RETURNS boolean LANGUAGE sql SET search_path = pg_catalog AS $$ SELECT false $$;

CREATE FUNCTION public.validation_profile_fence_before_write()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF public.validation_profile_fence_held(NEW.client_id, NEW.destination) THEN
            IF public.validation_profile_fence_review_insert(NEW) IS DISTINCT FROM TRUE THEN
                RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'fixture profile writer quarantine';
            END IF;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF public.validation_profile_fence_held(OLD.client_id, OLD.destination) THEN
            RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'fixture profile writer quarantine';
        END IF;
        RETURN OLD;
    ELSIF ROW(NEW.client_id, NEW.destination, NEW.generation_id, NEW.status, NEW.error,
              NEW.export_before_sha256, NEW.export_after_sha256)
        IS DISTINCT FROM
        ROW(OLD.client_id, OLD.destination, OLD.generation_id, OLD.status, OLD.error,
            OLD.export_before_sha256, OLD.export_after_sha256)
    THEN
        IF public.validation_profile_fence_held(OLD.client_id, OLD.destination)
           OR public.validation_profile_fence_held(NEW.client_id, NEW.destination)
        THEN
            RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'fixture profile writer quarantine';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER validation_profile_writer_quarantine
BEFORE INSERT OR DELETE OR UPDATE OF client_id, destination, generation_id, status, error,
                                      export_before_sha256, export_after_sha256
ON public.daily_batches
FOR EACH ROW EXECUTE FUNCTION public.validation_profile_fence_before_write();

-- The legacy URI continues to map to the same protected route while armed.
CREATE FUNCTION public.validation_profile_fence_hold_registration()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
    changed boolean;
    held boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        changed := true;
    ELSE
        changed := ROW(NEW.client_id, NEW.destination_id, NEW.spreadsheet_id,
                       NEW.sheet_id, NEW.tab_name, NEW.config_sha256, NEW.status)
                   IS DISTINCT FROM
                   ROW(OLD.client_id, OLD.destination_id, OLD.spreadsheet_id,
                       OLD.sheet_id, OLD.tab_name, OLD.config_sha256, OLD.status);
    END IF;
    IF changed THEN
        -- Lock the anchor even if this snapshot's marker was false.
        SELECT p.validation_writer_quarantine INTO held
          FROM public.client_delivery_profiles AS p
          WHERE p.client_id = OLD.client_id AND p.destination_id = OLD.destination_id
          FOR SHARE;
        IF held IS TRUE THEN
            RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'fixture profile writer quarantine';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER validation_profile_writer_quarantine_registration
BEFORE DELETE OR UPDATE OF client_id, destination_id, spreadsheet_id, sheet_id,
                           tab_name, config_sha256, status
ON public.client_sheet_destinations
FOR EACH ROW EXECUTE FUNCTION public.validation_profile_fence_hold_registration();

-- No generic cancellation/disarm path in this closed specimen.
CREATE FUNCTION public.validation_profile_fence_hold_identity()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE changed boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        changed := true;
    ELSE
        changed := ROW(NEW.client_id, NEW.destination_id, NEW.validation_writer_quarantine)
                   IS DISTINCT FROM
                   ROW(OLD.client_id, OLD.destination_id, OLD.validation_writer_quarantine);
    END IF;
    IF changed AND OLD.validation_writer_quarantine THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'fixture profile writer quarantine';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER validation_profile_writer_quarantine_identity
BEFORE DELETE OR UPDATE OF client_id, destination_id, validation_writer_quarantine
ON public.client_delivery_profiles
FOR EACH ROW EXECUTE FUNCTION public.validation_profile_fence_hold_identity();
