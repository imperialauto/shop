-- ADDITIVE ONLY: scan tool reports (LAUNCH) on jobs, matched by VIN (app/scan_reports.py).
-- The app does not create tables on start: until this runs, the job page leaves the scan card out, scan tool
-- emails wait as plain email, and every other page works. Apply BEFORE deploying.
-- Safe to run twice. Reverse with 20261207_scan_reports.down.sql (that deletes every saved scan report).
BEGIN;
CREATE TABLE IF NOT EXISTS scan_reports (
    id SERIAL PRIMARY KEY,
    repair_order_id INTEGER REFERENCES repair_orders(id) ON DELETE SET NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting', 'needs_job', 'filed', 'kept_out', 'failed')),
    source VARCHAR(16) NOT NULL DEFAULT 'email' CHECK (source IN ('email', 'import', 'upload')),
    mail_message_id INTEGER UNIQUE,  -- the email it came in on; no database link, so the mail inbox can still be rolled back on its own
    source_url TEXT,
    subject VARCHAR(255),
    vin VARCHAR(17),
    year INTEGER,
    make VARCHAR(64),
    model VARCHAR(128),
    odometer INTEGER,
    tested_at TIMESTAMPTZ,
    tool VARCHAR(32) DEFAULT 'LAUNCH',
    report_type VARCHAR(32),
    kind VARCHAR(8) CHECK (kind IS NULL OR kind IN ('pre', 'post')),
    kind_from VARCHAR(8),
    codes TEXT,
    ok_systems TEXT,
    hidden BOOLEAN NOT NULL DEFAULT FALSE,
    fingerprint VARCHAR(64) UNIQUE,
    filename VARCHAR(200),
    content_type VARCHAR(64),
    size INTEGER,
    data BYTEA,
    tries INTEGER NOT NULL DEFAULT 0,
    next_try_at TIMESTAMPTZ,
    last_error VARCHAR(255),
    question_id INTEGER,
    filed_by VARCHAR(64),
    filed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_scan_reports_repair_order_id ON scan_reports (repair_order_id);
CREATE INDEX IF NOT EXISTS ix_scan_reports_status ON scan_reports (status);
CREATE INDEX IF NOT EXISTS ix_scan_reports_vin ON scan_reports (vin);
COMMIT;
