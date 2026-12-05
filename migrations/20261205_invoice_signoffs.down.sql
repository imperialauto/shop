-- Reverses 20261205_invoice_signoffs.sql. Signed customer records are deleted: export the table first.
BEGIN;
DROP TABLE IF EXISTS invoice_signoffs;
COMMIT;
