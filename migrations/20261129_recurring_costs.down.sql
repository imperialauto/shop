-- Reverses 20261129_recurring_costs.sql. Drops every saved recurring cost and AI-call count.
-- Deploy code without the Costs page BEFORE running this, or the readiness check will fail.
BEGIN;
DROP TABLE IF EXISTS usage_counts;
DROP TABLE IF EXISTS recurring_costs;
COMMIT;
