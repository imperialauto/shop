-- Reverses 20261201_push_keys.sql. Phone alerts go off until a key is set again; every device must turn them on again.
BEGIN;
DROP TABLE IF EXISTS push_keys;
COMMIT;
