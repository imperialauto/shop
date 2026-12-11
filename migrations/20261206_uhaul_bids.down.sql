-- Reverses 20261206_uhaul_bids.sql. Drops the bid columns; requests saved as 'bid' or 'lost' keep that status.
-- Requires explicit owner approval.
BEGIN;
ALTER TABLE uhaul_requests DROP COLUMN IF EXISTS bid_by;
ALTER TABLE uhaul_requests DROP COLUMN IF EXISTS bid_eta_minutes;
ALTER TABLE uhaul_requests DROP COLUMN IF EXISTS bid_at;
COMMIT;
