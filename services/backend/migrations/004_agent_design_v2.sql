-- 004_agent_design_v2.sql — agent-design-v2 P0 (report §10)
-- * appointments.idempotency_key + unique index: one confirmed
--   appointment per code-generated draft key (item 4).
-- * handovers.packet JSONB: the handover packet (item 5).
-- Apply with: psql "$DATABASE_URL" -f 004_agent_design_v2.sql
-- or via the Supabase Management API database/query endpoint.

ALTER TABLE appointments
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);

CREATE UNIQUE INDEX IF NOT EXISTS uq_appointments_idempotency_key
    ON appointments (clinic_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE handovers
    ADD COLUMN IF NOT EXISTS packet JSONB;
