-- ADDITIVE ONLY: customer sign-off on an invoice, signed on the website (app/invoice_signoff.py).
-- The shop writes the statements; the customer agrees and signs on /sign/invoice/<id>; the signature is kept
-- with its time, IP address, browser and a copy of the statements and total signed, so no paper is kept.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261205_invoice_signoffs.down.sql (signed records are lost: export first).
BEGIN;
CREATE TABLE IF NOT EXISTS invoice_signoffs (
    id SERIAL PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    reference VARCHAR(40),
    statements TEXT NOT NULL,
    receipt_note TEXT,
    created_by VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT now(),
    signed_name VARCHAR(128),
    signature_data TEXT,
    signed_at TIMESTAMPTZ,
    signed_ip VARCHAR(64),
    signed_user_agent VARCHAR(300),
    signed_statements TEXT,
    signed_total DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS ix_invoice_signoffs_invoice_id ON invoice_signoffs (invoice_id);
COMMIT;
