-- Reverses 20261201_staff_access.sql. Drops the access log history; deploy code without
-- app/staff_access.py first.
BEGIN;
DROP TABLE IF EXISTS staff_access_log;
DROP TABLE IF EXISTS staff_access;
COMMIT;
