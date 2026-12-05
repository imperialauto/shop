-- ADDITIVE ONLY: the dashboard's own phone-alert signing key (Web Push / VAPID), made on the server by the
-- owner's Set Up Phone Alerts button on Settings (app/web_push.py make_server_key). One row, id 1.
-- The private key never leaves the server: no page, log or API shows it; phones only get the public half.
-- Used only while VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY are not set on the service.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261201_push_keys.down.sql (phone alerts go off; devices must turn them on again).
BEGIN;
CREATE TABLE IF NOT EXISTS push_keys (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    private_key TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMIT;
