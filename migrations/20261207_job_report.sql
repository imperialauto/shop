-- ADDITIVE ONLY: the repair report on every job's customer link and invoice (app/job_report.py).
-- One new table, job_report_items: technician notes, test results (with a reading, a result and a photo) and
-- recommended next steps, each with its own "customer sees it" switch. Nothing existing changes; the old
-- repair_orders.tech_notes box stays shop only.
-- Requires explicit owner approval before applying to any non-disposable database, after a fresh backup.
-- The code checks for the table and shows no report until it exists, so it can deploy before or after this.
-- Safe to run twice. Reverse with 20261207_job_report.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS job_report_items (
    id SERIAL PRIMARY KEY,
    repair_order_id INTEGER NOT NULL REFERENCES repair_orders(id),
    kind VARCHAR(8) NOT NULL,
    body TEXT NOT NULL,
    reading VARCHAR(120),
    result VARCHAR(8),
    estimate_job VARCHAR(80),
    attachment_id INTEGER REFERENCES ro_attachments(id) ON DELETE SET NULL,
    shown BOOLEAN NOT NULL DEFAULT true,
    hidden_reason VARCHAR(80),
    created_by VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_job_report_items_repair_order_id ON job_report_items (repair_order_id);
COMMIT;
