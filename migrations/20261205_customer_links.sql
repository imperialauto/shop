-- ADDITIVE ONLY: per-job choices for the customer link (app/customer_links.py): which sections the customer sees,
-- a note at the top, a QuickBooks card link, photo captions and which finding a photo shows under, and when the
-- customer opened the page. One row per job, made the first time the office saves choices or the customer opens it.
-- Until this runs, the customer page still shows every default section; only saving choices and the opened time wait.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261205_customer_links.down.sql (choices, captions and opened times are lost).
BEGIN;
CREATE TABLE IF NOT EXISTS customer_links (
    repair_order_id INTEGER PRIMARY KEY REFERENCES repair_orders(id),
    shows TEXT,
    top_note TEXT,
    pay_link TEXT,
    photo_notes TEXT,
    first_opened_at TIMESTAMPTZ,
    last_opened_at TIMESTAMPTZ,
    open_count INTEGER NOT NULL DEFAULT 0,
    updated_by VARCHAR(64),
    updated_at TIMESTAMPTZ
);
COMMIT;
