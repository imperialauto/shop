-- Reverses 20261205_tech_links.sql. Techs' cells and companies and every job link are dropped; links-only techs
-- stay in the Tech dropdown but can't be texted. Their logins stay locked (no one knows the password) until reset.
BEGIN;
DROP TABLE IF EXISTS tech_job_links;
DROP TABLE IF EXISTS tech_contacts;
COMMIT;
