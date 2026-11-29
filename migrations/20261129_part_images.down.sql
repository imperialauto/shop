-- Reverses 20261129_part_images.sql. Drops every saved part picture and product link.
-- Deploy code without these columns BEFORE running this, or job pages will fail.
BEGIN;
ALTER TABLE parts_orders DROP COLUMN IF EXISTS part_link;
ALTER TABLE parts_orders DROP COLUMN IF EXISTS image_url;
ALTER TABLE line_items DROP COLUMN IF EXISTS part_link;
ALTER TABLE line_items DROP COLUMN IF EXISTS part_image_url;
COMMIT;
