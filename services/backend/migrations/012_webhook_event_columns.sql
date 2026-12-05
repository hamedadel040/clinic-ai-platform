-- 012_webhook_event_columns.sql — the WebhookEvent replay-guard columns.
--
-- The webhook ingress (app/modules/conversations/routers/webhooks.py,
-- _ingest_one) inserts `external_event_id` (sha256 of the signed delivery
-- bytes) and `signature_valid`, with a unique index on (provider,
-- external_event_id) as the replay guard — but neither the model nor
-- migration 001 had those columns, so every real signed delivery died
-- with:
--   sqlalchemy.exc.CompileError: Unconsumed column names:
--   external_event_id, signature_valid
-- (found live 2026-12-05, Railway deployment 5645d2a2, while Hamed was
-- testing the WhatsApp test number; the endpoint answered 500 and no
-- reply was ever sent). Same class of gap as the missing
-- resolve_channel_tenant functions fixed by migration 009 and the
-- missing webhook_events.last_error fixed by migration 010.
--
-- external_event_id is nullable: rows written before this migration have
-- none, and Postgres treats NULLs as distinct in a unique index, so the
-- old rows never collide with each other or with a real digest.
-- signature_valid is NOT NULL DEFAULT TRUE: an invalid signature is
-- refused before the insert ever runs, so every stored row verified.

ALTER TABLE webhook_events
    ADD COLUMN IF NOT EXISTS external_event_id TEXT;
ALTER TABLE webhook_events
    ADD COLUMN IF NOT EXISTS signature_valid BOOLEAN NOT NULL DEFAULT TRUE;

CREATE UNIQUE INDEX IF NOT EXISTS uq_webhook_events_provider_external
    ON webhook_events (provider, external_event_id);
