-- Reverses 20261207_scan_reports.sql. Deletes every saved scan report: take a backup first.
BEGIN;
DROP TABLE IF EXISTS scan_reports;
COMMIT;
