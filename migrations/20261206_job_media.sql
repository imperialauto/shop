-- ADDITIVE ONLY: photos and videos on each estimate job, with a short "why" note the customer reads.
-- Two nullable columns: ro_attachments.estimate_job (the "[Job name]" a photo or video shows) and
-- customer_links.job_notes (JSON {"<job name, lower case>": "why this job is needed"}).
-- Existing photos keep a blank job and show where they did before.
-- Requires explicit owner approval before applying to any non-disposable database, after a fresh backup.
-- The app does not create columns on start, and every page that reads job photos selects these columns:
-- apply BEFORE deploying the code that uses them. Safe to run twice. Reverse with 20261206_job_media.down.sql.
BEGIN;
ALTER TABLE ro_attachments ADD COLUMN IF NOT EXISTS estimate_job VARCHAR(80);
ALTER TABLE customer_links ADD COLUMN IF NOT EXISTS job_notes TEXT;
COMMIT;
