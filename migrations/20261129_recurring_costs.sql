-- ADDITIVE ONLY: the Costs page (app/cost_model.py, app/routes/costs.py). recurring_costs holds every
-- subscription, service and pay-per-use charge the owner adds; usage_counts holds this server's own monthly
-- count of paid AI calls. Owner-only pages; customers never see these. Nothing here touches a real account.
-- Requires explicit owner approval before applying to any non-disposable database.
-- The app does not create tables on start and the readiness check expects these tables:
-- apply BEFORE deploying the code that uses them.
-- Safe to run twice. Reverse with 20261129_recurring_costs.down.sql.
BEGIN;
CREATE TABLE IF NOT EXISTS recurring_costs (
  id SERIAL PRIMARY KEY,
  name VARCHAR(80) NOT NULL,
  scope VARCHAR(12) NOT NULL DEFAULT 'business',
  category VARCHAR(16) NOT NULL DEFAULT 'other',
  billing VARCHAR(10) NOT NULL DEFAULT 'monthly',
  amount_cents INTEGER NOT NULL DEFAULT 0,
  unit_micros INTEGER NOT NULL DEFAULT 0,
  unit_label VARCHAR(24),
  meter VARCHAR(24),
  units_typed INTEGER,
  next_charge DATE,
  last_charged_on DATE,
  last_charged_cents INTEGER,
  status VARCHAR(10) NOT NULL DEFAULT 'active',
  confirmed BOOLEAN NOT NULL DEFAULT TRUE,
  source VARCHAR(12) NOT NULL DEFAULT 'typed',
  note VARCHAR(200),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_on DATE,
  to_cut BOOLEAN NOT NULL DEFAULT FALSE,
  CONSTRAINT recurring_cost_scope_ck CHECK (scope IN ('business','personal')),
  CONSTRAINT recurring_cost_billing_ck CHECK (billing IN ('weekly','monthly','quarterly','yearly','per_use')),
  CONSTRAINT recurring_cost_status_ck CHECK (status IN ('active','paused','canceled')),
  CONSTRAINT recurring_cost_amount_ck CHECK (amount_cents >= 0 AND unit_micros >= 0)
);
-- Added the same night as the table, before it was applied anywhere but a disposable test copy:
ALTER TABLE recurring_costs ADD COLUMN IF NOT EXISTS to_cut BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS ix_recurring_costs_scope_status ON recurring_costs (scope, status);
CREATE TABLE IF NOT EXISTS usage_counts (
  id SERIAL PRIMARY KEY,
  meter VARCHAR(24) NOT NULL,
  month VARCHAR(7) NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT uq_usage_counts_meter_month UNIQUE (meter, month)
);
COMMIT;
