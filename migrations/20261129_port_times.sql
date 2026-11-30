-- ADDITIVE ONLY: port-to-port times for mobile jobs (left shop, on site, work done, back at shop) and the
-- private links a phone's Shortcuts automations post to. Existing jobs, appointments and invoices are untouched.
-- The app does NOT create tables on start. Apply this, then set PORT_TIMES_ENABLED=true; until both, the job
-- page shows no Port to port card and the startup check skips these tables.
-- Run with owner approval, after a fresh backup. Safe to run twice.
BEGIN;
CREATE TABLE IF NOT EXISTS job_trips (
    id SERIAL PRIMARY KEY,
    repair_order_id INTEGER NOT NULL UNIQUE REFERENCES repair_orders(id) ON DELETE CASCADE,
    site_address VARCHAR(600),
    site_lat DOUBLE PRECISION,
    site_lng DOUBLE PRECISION,
    site_checked_at TIMESTAMPTZ,
    left_at TIMESTAMPTZ,
    on_site_at TIMESTAMPTZ,
    done_at TIMESTAMPTZ,
    back_at TIMESTAMPTZ,
    auto_steps VARCHAR(64),
    updated_by VARCHAR(64),
    updated_at TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE IF NOT EXISTS phone_links (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label VARCHAR(64),
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    created_by VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    last_said VARCHAR(200),
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_phone_links_user_id ON phone_links (user_id);
COMMIT;
