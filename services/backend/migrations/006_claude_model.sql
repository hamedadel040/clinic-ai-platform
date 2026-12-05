-- 006_claude_model: per-clinic model choice for the clinic agent.
-- clinics.llm_model is NULL by default (= platform default LLM_MODEL
-- env var). A value must be one of the verified ids in
-- app/modules/ai/agents/clinic/llm.py: MODEL_OPTIONS (enforced by
-- PATCH /api/agent/config, not by a DB check). The app also backfills
-- this column idempotently at startup (app/core/db.py), so a deploy
-- without the migration still boots; run the migration as the source
-- of truth.
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS llm_model VARCHAR(128);
