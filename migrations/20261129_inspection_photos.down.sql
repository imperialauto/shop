-- Reverses 20261129_inspection_photos.sql. Photos stay; only their inspection-area tag is dropped.
-- Deploy code without the column first, then run this. Requires explicit owner approval.
BEGIN;
ALTER TABLE ro_attachments DROP COLUMN IF EXISTS inspection_area;
COMMIT;
