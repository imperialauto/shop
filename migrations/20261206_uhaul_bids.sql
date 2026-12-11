-- ADDITIVE ONLY: U-Haul bids (app/uhaul.py bid/lost).
-- uhaul_requests gets three empty columns for the bid the owner sent on U-Haul's page: when, the ETA, and who.
-- New statuses 'bid' and 'lost' fit the existing VARCHAR(16) status column; no row is changed.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261206_uhaul_bids.down.sql.
BEGIN;
ALTER TABLE uhaul_requests ADD COLUMN IF NOT EXISTS bid_at TIMESTAMPTZ;
ALTER TABLE uhaul_requests ADD COLUMN IF NOT EXISTS bid_eta_minutes INTEGER;
ALTER TABLE uhaul_requests ADD COLUMN IF NOT EXISTS bid_by VARCHAR(64);
COMMIT;
