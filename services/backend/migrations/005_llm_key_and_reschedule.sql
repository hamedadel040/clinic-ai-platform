-- 005_llm_key_and_reschedule.sql — per-clinic LLM key + reschedule idempotency (2026-12-05)
-- * clinic_llm_keys: one encrypted LLM API key per tenant (set via
--   PUT /api/settings/llm-key). The key is NEVER stored in plaintext:
--   encrypted_key holds the v1 envelope (nonce + HMAC tag + ciphertext,
--   base64) from app.modules.ai.agents.clinic.llm_keys, derived from
--   AUTH_SECRET. key_hint is only the last 4 characters, for the status
--   endpoint. Rotating AUTH_SECRET invalidates stored keys (decryption
--   fails closed; the admin re-pastes the key).
-- * appointments.reschedule_idempotency_key: POST
--   /api/appointments/{id}/reschedule stores the caller's key here so a
--   retried reschedule returns the already-moved row.
-- Apply with: psql "$DATABASE_URL" -f 005_llm_key_and_reschedule.sql
-- (Local dev / Railway: app.core.db.init_db() creates the new table and
-- backfills the column idempotently, so a deploy without running this
-- file still works — the migration remains the source of truth.)

CREATE TABLE IF NOT EXISTS clinic_llm_keys (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	clinic_id UUID NOT NULL,
	encrypted_key TEXT NOT NULL,
	key_hint VARCHAR(8) NOT NULL DEFAULT '',
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (tenant_id),
	FOREIGN KEY (tenant_id) REFERENCES tenants (id),
	FOREIGN KEY (clinic_id) REFERENCES clinics (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_clinic_llm_keys_tenant ON clinic_llm_keys(tenant_id);

ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reschedule_idempotency_key VARCHAR(128);
