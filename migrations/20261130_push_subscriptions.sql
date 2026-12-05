-- ADDITIVE ONLY: phone alerts (Web Push, app/web_push.py). One row per phone or browser that said yes to alerts:
-- the push service address and the device's public keys, never message text.
-- Also an index so the app's live pulse (app/live_pulse.py) reads the newest line yes/no without a table scan.
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create tables on start. Apply this BEFORE setting VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY /
-- VAPID_SUBJECT on the service: until the keys are set, phone alerts are off and /readyz does not expect the table.
-- Safe to run twice. Reverse with 20261130_push_subscriptions.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh VARCHAR(200) NOT NULL,
    auth VARCHAR(64) NOT NULL,
    user_agent VARCHAR(200),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_ok_at TIMESTAMPTZ,
    failed_count INTEGER NOT NULL DEFAULT 0,
    disabled_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_push_subscriptions_user_id ON push_subscriptions (user_id);
CREATE INDEX IF NOT EXISTS ix_line_items_decided_at ON line_items (decided_at);
COMMIT;
