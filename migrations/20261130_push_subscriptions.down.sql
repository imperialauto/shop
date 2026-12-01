-- Reverses 20261130_push_subscriptions.sql. Every phone has to turn alerts on again afterwards.
-- Unset VAPID_PRIVATE_KEY (phone alerts off) BEFORE running this, or /readyz will report the table missing.
BEGIN;
DROP INDEX IF EXISTS ix_line_items_decided_at;
DROP TABLE IF EXISTS push_subscriptions;
COMMIT;
