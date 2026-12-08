-- Reverses 20261207_job_report.sql. Drops the repair report rows; photos and the old tech notes stay.
-- Requires explicit owner approval.
BEGIN;
DROP TABLE IF EXISTS job_report_items;
COMMIT;
