-- ADDITIVE ONLY: automatic access removal for staff logins (app/staff_access.py).
-- staff_access: when each login was last used, and when its sessions were ended.
-- staff_access_log: every login created, turned off (by the owner or automatically), turned on or reset.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Apply BEFORE deploying the code that uses it (the code skips these checks until the tables exist).
-- Safe to run twice. Reverse with 20261201_staff_access.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS staff_access (
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  last_seen_at TIMESTAMPTZ,
  sessions_ended_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS staff_access_log (
  id SERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  user_id INTEGER NOT NULL REFERENCES users(id),
  actor_user_id INTEGER REFERENCES users(id),
  action VARCHAR(40) NOT NULL,
  detail VARCHAR(200)
);
CREATE INDEX IF NOT EXISTS ix_staff_access_log_at ON staff_access_log (at);
CREATE INDEX IF NOT EXISTS ix_staff_access_log_user_id ON staff_access_log (user_id);
COMMIT;
