-- 002_dashboard_api.sql — dashboard REST API (2026-12-05)
-- Adds password auth to users, dashboard settings columns to clinics,
-- retry bookkeeping to clinic_agent_jobs, and the llm_usage table.
-- Apply with: psql "$DATABASE_URL" -f 002_dashboard_api.sql
-- (Local dev / Railway: app.core.db.init_db() also adds any missing
-- columns idempotently, so a deploy without running this file still works.)

ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name VARCHAR(255);
ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255);
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS reset_token_hash VARCHAR(255);
ALTER TABLE users ADD COLUMN IF NOT EXISTS reset_expires_at TIMESTAMP WITH TIME ZONE;

ALTER TABLE clinics ADD COLUMN IF NOT EXISTS whatsapp_phone_number_id VARCHAR(64);
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS whatsapp_display VARCHAR(255);
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS booking_link_url TEXT;
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS review_link TEXT;
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS retention_days INTEGER NOT NULL DEFAULT 30;
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS group_name VARCHAR(255);
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS size VARCHAR(15) NOT NULL DEFAULT 'solo';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS plan VARCHAR(15) NOT NULL DEFAULT 'standard';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS slug VARCHAR(64);
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS modules JSON NOT NULL DEFAULT '[]';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS module_settings JSON NOT NULL DEFAULT '{}';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS limits JSON NOT NULL DEFAULT '{}';
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS sheet_id VARCHAR(255);
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS storage_adapter VARCHAR(31) NOT NULL DEFAULT 'embedded';

ALTER TABLE clinic_agent_jobs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE clinic_agent_jobs ADD COLUMN IF NOT EXISTS last_error TEXT;

ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS details TEXT;

CREATE TABLE IF NOT EXISTS llm_usage (
	id UUID NOT NULL,
	clinic_id UUID,
	date VARCHAR(10) NOT NULL,
	purpose VARCHAR(63) NOT NULL,
	model VARCHAR(127),
	tokens_in INTEGER NOT NULL,
	tokens_out INTEGER NOT NULL,
	cost_usd NUMERIC(14, 6) NOT NULL,
	tenant_id UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE,
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);
CREATE INDEX IF NOT EXISTS ix_llm_usage_tenant_clinic_date
	ON llm_usage (tenant_id, clinic_id, date);
