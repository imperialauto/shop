-- ADDITIVE ONLY: passkeys for staff sign-in and the money pages (app/passkeys.py, app/routes/passkeys.py).
-- Stores each passkey's public key and counter only; the private key never leaves the person's device.
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create tables on start and the readiness check expects this table:
-- apply BEFORE deploying the code that uses it.
-- Safe to run twice. Reverse with 20261130_user_passkeys.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS user_passkeys (
  id SERIAL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  credential_id VARCHAR(512) NOT NULL UNIQUE,
  public_key TEXT NOT NULL,
  sign_count BIGINT NOT NULL DEFAULT 0,
  name VARCHAR(60) NOT NULL DEFAULT 'Passkey',
  transports VARCHAR(120),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_user_passkeys_user_id ON user_passkeys (user_id);
COMMIT;
