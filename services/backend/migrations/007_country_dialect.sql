-- 007_country_dialect: the agent's dialect follows the clinic's country.
-- clinics.country is the new source of truth (target markets only — see
-- app/modules/ai/agents/clinic/countries.py: sa/ae/qa/kw/us/gb/de/fr).
-- There is NO Egypt option anywhere. Existing rows default to Saudi
-- Arabia; rows that still had the generic "gulf" dialect move to the
-- new Saudi default. Rows with the legacy "egyptian" dialect are left
-- untouched (the value still renders, but no code path sets it and the
-- UI never offers it). The app also backfills this column idempotently
-- at startup (app/core/db.py), so a deploy without the migration still
-- boots; run the migration as the source of truth.
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS country VARCHAR(7) DEFAULT 'sa';
UPDATE clinics SET country = 'sa' WHERE country IS NULL;
UPDATE clinics SET dialect = 'saudi' WHERE dialect = 'gulf';
