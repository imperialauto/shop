-- ADDITIVE ONLY: techs who get jobs by text (app/tech_links.py).
-- tech_contacts: a tech's cell, company and whether they're links only (no dashboard login), one row per users.id.
-- tech_job_links: private one-job links texted from the shop line. Only a hash of each link is kept; the text's
-- wording is kept until the messaging service picks it up, then cleared.
-- Nothing in users changes. Until this runs, the Team cell/company fields, the Text job link button and /t/ pages stay off.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261205_tech_links.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS tech_contacts (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    phone VARCHAR(16),
    company VARCHAR(80),
    links_only BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by VARCHAR(64),
    updated_at TIMESTAMPTZ DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS tech_contacts_phone_key ON tech_contacts (phone) WHERE phone IS NOT NULL;
CREATE TABLE IF NOT EXISTS tech_job_links (
    id SERIAL PRIMARY KEY,
    repair_order_id INTEGER NOT NULL REFERENCES repair_orders(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    pending_text TEXT,
    created_by VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT now(),
    last_opened_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS tech_job_links_ro ON tech_job_links (repair_order_id);
CREATE INDEX IF NOT EXISTS tech_job_links_user ON tech_job_links (user_id);
COMMIT;
