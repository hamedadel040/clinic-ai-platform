-- 016_latency_instrumentation.sql — per-stage latency + reasoning on agent traces.
--
-- Hamed's latency budget (2026-12-06): a patient-visible reply must
-- arrive in UNDER 30 seconds; 60 seconds is the absolute maximum.
-- To find where the time goes, every trace now carries:
--   latency_breakdown JSONB — the ms-precision end-to-end breakdown
--     (queue/drain wait, turn stages, each model call broken into its
--     retry attempts with per-attempt ms + HTTP status, tools);
--   total_latency_ms INTEGER — inbound received -> reply committed;
--   budget_status VARCHAR(16) — "ok" | "over_30s" | "over_60s" |
--     "unknown" (no inbound timestamp: simulator / chat API turns);
--   reasoning TEXT — the model's own thinking, verbatim, when the
--     provider returned it separately from the reply.
-- A budget breach is observability only: it is recorded, never acted
-- on (no different reply, no handover).
--
-- The table is also created by SQLAlchemy create_all in init_db()
-- (AgentTrace in app/modules/ai/agents/clinic/models.py), so a deploy
-- without running this file still boots — but run the migration as
-- the source of truth for Supabase.
--
-- Apply with: psql "$DATABASE_URL" -f 016_latency_instrumentation.sql

ALTER TABLE agent_traces
    ADD COLUMN IF NOT EXISTS latency_breakdown JSONB NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS total_latency_ms INTEGER,
    ADD COLUMN IF NOT EXISTS budget_status VARCHAR(16) NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS reasoning TEXT;

CREATE INDEX IF NOT EXISTS ix_agent_traces_budget
    ON agent_traces (tenant_id, budget_status, created_at);
