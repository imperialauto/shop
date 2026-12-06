-- ADDITIVE ONLY: guided tips for office logins (app/staff_guide.py).
-- staff_guide: one row per office login: tips on or off, and which of the five lessons are done.
-- Nothing in users changes. Until this runs, the Guide button, the tips and the Team "Tips" switch stay off.
-- Requires explicit owner approval before applying to any non-disposable database.
-- Safe to run twice. Reverse with 20261206_staff_guide.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS staff_guide (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    tips_on BOOLEAN NOT NULL DEFAULT TRUE,
    done TEXT NOT NULL DEFAULT '',
    updated_by VARCHAR(64),
    updated_at TIMESTAMPTZ DEFAULT now()
);
COMMIT;
