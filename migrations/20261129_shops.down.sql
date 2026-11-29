-- Reverses 20261129_shops.sql. Deploy code without shop_id first. Drops every shop's rows' shop_id:
-- only safe while shop 1 is the only shop with data.
BEGIN;
ALTER TABLE users DROP COLUMN IF EXISTS shop_id;
ALTER TABLE customers DROP COLUMN IF EXISTS shop_id;
ALTER TABLE vehicles DROP COLUMN IF EXISTS shop_id;
ALTER TABLE repair_orders DROP COLUMN IF EXISTS shop_id;
ALTER TABLE line_items DROP COLUMN IF EXISTS shop_id;
ALTER TABLE parts_orders DROP COLUMN IF EXISTS shop_id;
ALTER TABLE communications DROP COLUMN IF EXISTS shop_id;
ALTER TABLE invoices DROP COLUMN IF EXISTS shop_id;
ALTER TABLE payments DROP COLUMN IF EXISTS shop_id;
ALTER TABLE job_deposits DROP COLUMN IF EXISTS shop_id;
ALTER TABLE appointments DROP COLUMN IF EXISTS shop_id;
DROP TABLE IF EXISTS shops;
COMMIT;
