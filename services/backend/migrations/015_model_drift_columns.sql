-- 015_model_drift_columns.sql — model columns added without a migration.
--
-- P1+P2 (commit 5ad6512) added five columns to the SQLAlchemy models
-- with no migration file: clinics.booking_autonomy,
-- clinics.shadow_mode, clinic_knowledge_items.effective_from,
-- handovers.accepted_at and handovers.accepted_by. The live Supabase
-- tables never got them, so every SELECT of a Clinic row failed with
-- "column clinics.booking_autonomy does not exist" — and
-- POST /api/jobs/run loads every clinic OUTSIDE its per-clinic try,
-- so the whole cron call 500'd from the P1+P2 deploy (2026-12-06
-- ~04:53 UTC) until this migration. The same drift would 500
-- GET /api/handovers/unaccepted (Handover rows) and knowledge-item
-- loads. The test suite never caught it: the test DB is built with
-- create_all from the models, so the columns always exist there.
--
-- Apply with: psql "$DATABASE_URL" -f 015_model_drift_columns.sql

ALTER TABLE clinics ADD COLUMN IF NOT EXISTS booking_autonomy VARCHAR(15) NOT NULL DEFAULT 'auto_book';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS shadow_mode BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE clinic_knowledge_items ADD COLUMN IF NOT EXISTS effective_from TIMESTAMPTZ;
ALTER TABLE handovers ADD COLUMN IF NOT EXISTS accepted_at TIMESTAMPTZ;
ALTER TABLE handovers ADD COLUMN IF NOT EXISTS accepted_by VARCHAR(255);
