-- Reverses 20261130_user_passkeys.sql. Removes every saved passkey.
BEGIN;
DROP TABLE IF EXISTS user_passkeys;
COMMIT;
