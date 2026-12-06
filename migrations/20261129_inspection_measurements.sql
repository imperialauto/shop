-- ADDITIVE ONLY: inspection readings (app/inspection_measurements.py). An inspection row keeps its readings
-- as JSON text: tire tread in 32nds, brake pad and rotor thickness in mm, and the battery test.
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create columns on start, and the job page and the customer's status page read this column:
-- apply BEFORE deploying the code that uses it (the readiness check expects it).
-- Safe to run twice. Reverse with 20261129_inspection_measurements.down.sql.
BEGIN;
ALTER TABLE ro_inspection_items ADD COLUMN IF NOT EXISTS measurements TEXT;
COMMIT;
