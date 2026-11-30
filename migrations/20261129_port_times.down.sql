-- Undo 20261129_port_times.sql. Drops only the trip times and phone links. Jobs and appointments stay.
-- Set PORT_TIMES_ENABLED back to false first. Run with owner approval.
BEGIN;
DROP TABLE IF EXISTS phone_links;
DROP TABLE IF EXISTS job_trips;
COMMIT;
