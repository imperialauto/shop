-- Reverses 20261129_inspection_measurements.sql. Drops every saved inspection reading.
-- Deploy code without this column BEFORE running this, or job pages will fail.
BEGIN;
ALTER TABLE ro_inspection_items DROP COLUMN IF EXISTS measurements;
COMMIT;
