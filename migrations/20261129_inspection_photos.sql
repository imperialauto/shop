-- ADDITIVE ONLY: a photo can sit next to one inspection item ("Brakes · Needs attention").
-- One nullable column on ro_attachments; existing photos keep a blank area and still show with the job's photos.
-- Requires explicit owner approval before applying to any non-disposable database, after a fresh backup.
-- The app does not create columns on start, and every page that reads job photos selects this column:
-- apply BEFORE deploying the code that uses it. Safe to run twice. Reverse with 20261129_inspection_photos.down.sql.
BEGIN;
ALTER TABLE ro_attachments ADD COLUMN IF NOT EXISTS inspection_area VARCHAR(80);
COMMIT;
