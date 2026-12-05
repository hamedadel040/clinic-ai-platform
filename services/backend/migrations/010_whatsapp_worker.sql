-- 010_whatsapp_worker.sql — the WhatsApp delivery worker's columns.
--
-- Apply to Supabase before/after deploy. The app also backfills the
-- messages columns idempotently at startup (app/core/db.py
-- _DASHBOARD_COLUMNS) and creates webhook_events.last_error via
-- create_all, so a deploy without this migration still boots — but run
-- the migration as the source of truth.
--
-- messages.send_attempts / next_attempt_at: the worker's retry
-- bookkeeping (see app/modules/conversations/worker.py). While a row
-- is status='sending', next_attempt_at is the claim deadline; a row
-- still 'sending' past it belongs to a worker that died mid-send.
-- webhook_events.last_error: §24 quarantine text. The column was
-- missing from the model and migration 001, so
-- IngestService.mark_webhook_event_failed crashed on the very path
-- that quarantines a failed webhook event; the webhook drain needs it.

ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS send_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_messages_outbound_drain
    ON messages (tenant_id, channel, status, created_at);

ALTER TABLE webhook_events
    ADD COLUMN IF NOT EXISTS last_error TEXT;
