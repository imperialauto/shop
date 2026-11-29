-- ADDITIVE ONLY: part pictures (app/part_images.py). A part line keeps the link the office pasted and the
-- picture found from it; a parts order keeps a picture of the part, so the shop sees what it is picking up.
-- Shop pages only; customers never see these.
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create columns on start, and every page that reads job lines selects these columns:
-- apply BEFORE deploying the code that uses them (the readiness check expects them).
-- Safe to run twice. Reverse with 20261129_part_images.down.sql.
BEGIN;
ALTER TABLE line_items ADD COLUMN IF NOT EXISTS part_image_url TEXT;
ALTER TABLE line_items ADD COLUMN IF NOT EXISTS part_link TEXT;
ALTER TABLE parts_orders ADD COLUMN IF NOT EXISTS image_url TEXT;
ALTER TABLE parts_orders ADD COLUMN IF NOT EXISTS part_link TEXT;
COMMIT;
