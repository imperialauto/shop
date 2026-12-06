-- Reverses 20261206_job_media.sql. Photos and videos stay; only their job tag and the jobs' "why" notes are dropped.
-- Deploy code without the columns first, then run this. Requires explicit owner approval.
BEGIN;
ALTER TABLE ro_attachments DROP COLUMN IF EXISTS estimate_job;
ALTER TABLE customer_links DROP COLUMN IF EXISTS job_notes;
COMMIT;
