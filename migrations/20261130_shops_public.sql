-- ADDITIVE ONLY: each shop's own website bookings, leads and Needs-you items (multi-shop version).
-- Requires explicit owner approval before applying to any non-disposable database. Apply after
-- 20261129_shops.sql and BEFORE deploying the code that has shop_id on these models.
-- Every existing row becomes shop 1 (Imperial), so nothing changes for Imperial. Nothing is filtered
-- until MULTI_SHOP_ENABLED=true. Safe to run twice. Reverse with 20261130_shops_public.down.sql.
BEGIN;
DO $$ BEGIN
  IF to_regclass('dispatch_items') IS NOT NULL THEN
    ALTER TABLE dispatch_items ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
    CREATE INDEX IF NOT EXISTS ix_dispatch_items_shop_id ON dispatch_items (shop_id);
  END IF;
END $$;
DO $$ BEGIN
  IF to_regclass('service_leads') IS NOT NULL THEN
    ALTER TABLE service_leads ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
    CREATE INDEX IF NOT EXISTS ix_service_leads_shop_id ON service_leads (shop_id);
  END IF;
END $$;
DO $$ BEGIN
  IF to_regclass('booking_slots') IS NOT NULL THEN
    ALTER TABLE booking_slots ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
    CREATE INDEX IF NOT EXISTS ix_booking_slots_shop_id ON booking_slots (shop_id);
  END IF;
END $$;
COMMIT;
