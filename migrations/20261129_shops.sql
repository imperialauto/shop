-- ADDITIVE ONLY: shops (tenants) for the multi-shop version. Imperial Auto Care is shop 1 (app/tenancy.py).
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create columns on start: apply BEFORE deploying the code that has shop_id on these models.
-- Every existing row becomes shop 1, so nothing changes for Imperial. Nothing is filtered until
-- MULTI_SHOP_ENABLED=true. Safe to run twice. Reverse with 20261129_shops.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS shops (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(128) NOT NULL,
    kind VARCHAR(16) NOT NULL DEFAULT 'shop',
    phone VARCHAR(32),
    timezone VARCHAR(64) NOT NULL DEFAULT 'America/Phoenix',
    track_arrivals BOOLEAN NOT NULL DEFAULT false,
    is_test BOOLEAN NOT NULL DEFAULT false,
    is_active BOOLEAN NOT NULL DEFAULT true,
    settings_json TEXT,
    created_at TIMESTAMP DEFAULT now()
);
INSERT INTO shops (id, slug, name, kind) VALUES (1, 'imperial', 'Imperial Auto Care', 'both') ON CONFLICT (id) DO NOTHING;
SELECT setval(pg_get_serial_sequence('shops', 'id'), GREATEST((SELECT MAX(id) FROM shops), 1));
ALTER TABLE users ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_users_shop_id ON users (shop_id);
ALTER TABLE customers ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_customers_shop_id ON customers (shop_id);
ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_vehicles_shop_id ON vehicles (shop_id);
ALTER TABLE repair_orders ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_repair_orders_shop_id ON repair_orders (shop_id);
ALTER TABLE line_items ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_line_items_shop_id ON line_items (shop_id);
ALTER TABLE parts_orders ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_parts_orders_shop_id ON parts_orders (shop_id);
ALTER TABLE communications ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_communications_shop_id ON communications (shop_id);
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_invoices_shop_id ON invoices (shop_id);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_payments_shop_id ON payments (shop_id);
ALTER TABLE job_deposits ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_job_deposits_shop_id ON job_deposits (shop_id);
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS shop_id INTEGER NOT NULL DEFAULT 1 REFERENCES shops(id);
CREATE INDEX IF NOT EXISTS ix_appointments_shop_id ON appointments (shop_id);
COMMIT;
