-- Reverses 20261130_shops_public.sql. Deploy code without shop_id on these models first.
-- Only safe while shop 1 is the only shop with data.
BEGIN;
ALTER TABLE IF EXISTS dispatch_items DROP COLUMN IF EXISTS shop_id;
ALTER TABLE IF EXISTS service_leads DROP COLUMN IF EXISTS shop_id;
ALTER TABLE IF EXISTS booking_slots DROP COLUMN IF EXISTS shop_id;
COMMIT;
