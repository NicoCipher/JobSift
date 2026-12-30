-- Reviewed, opt-in schema installation only. Never run from application startup.
-- Existing rows retain the verified purpose and exact request/config digests.
BEGIN;
ALTER TABLE client_sheet_destinations
    ADD COLUMN purpose TEXT NOT NULL DEFAULT 'verified' CHECK (purpose IN ('verified','needs_review')),
    ADD COLUMN preview_of_destination_id TEXT,
    ADD CHECK ((purpose='verified' AND preview_of_destination_id IS NULL)
            OR (purpose='needs_review' AND preview_of_destination_id IS NOT NULL));
ALTER TABLE daily_batches
    ADD COLUMN purpose TEXT NOT NULL DEFAULT 'verified' CHECK (purpose IN ('verified','needs_review')),
    ADD COLUMN preview_key TEXT UNIQUE,
    ADD CHECK ((purpose='verified' AND preview_key IS NULL)
            OR (purpose='needs_review' AND preview_key IS NOT NULL));
COMMIT;
