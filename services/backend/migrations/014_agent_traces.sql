-- 014_agent_traces.sql — the agent-thinking trace table.
--
-- One row per patient-agent turn (see
-- app/modules/ai/agents/clinic/trace.py): the exact messages sent to
-- the model, every tool call with arguments + result, every
-- gate/verdict, timings, tokens and the model id. Written by
-- run_clinic_turn for every turn; read by GET /api/agent/traces
-- (staff-only, tenant-scoped).
--
-- The table is also created by SQLAlchemy create_all in init_db()
-- (AgentTrace in app/modules/ai/agents/clinic/models.py), so a deploy
-- without running this file still boots — but run the migration as
-- the source of truth for Supabase.
--
-- PII: transcript holds patient messages, patient_phone holds the
-- number. Rows are retained only as long as the clinic keeps data —
-- purge with trace.purge_old_traces (clinic retention_days, 30).
-- Image URLs are redacted to "[image]" before storage, so no signed
-- provider URL is kept.
--
-- Apply with: psql "$DATABASE_URL" -f 014_agent_traces.sql

CREATE TABLE IF NOT EXISTS agent_traces (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL,
    clinic_id UUID REFERENCES clinics (id) ON DELETE CASCADE,
    conversation_id UUID,
    run_id UUID,
    inbound_message_id UUID,
    patient_phone VARCHAR(31),
    patient_name VARCHAR(255),
    channel VARCHAR(31),
    model VARCHAR(127),
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    transcript JSON NOT NULL DEFAULT '[]',
    tool_calls JSON NOT NULL DEFAULT '[]',
    decisions JSON NOT NULL DEFAULT '{}',
    timings JSON NOT NULL DEFAULT '{}',
    reply TEXT,
    outcome VARCHAR(31) NOT NULL DEFAULT 'replied',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_agent_traces_tenant_created
    ON agent_traces (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_agent_traces_conversation
    ON agent_traces (tenant_id, conversation_id);
