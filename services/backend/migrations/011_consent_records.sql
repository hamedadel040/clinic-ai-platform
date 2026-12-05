-- 011_consent_records.sql — the real marketing-consent store
-- (audit review-2 item 7a).
--
-- Apply to Supabase before/after deploy. The app also creates the
-- table via create_all (app/core/consent.py::ConsentRecord), so a
-- deploy without this migration still boots — but run the migration
-- as the source of truth.
--
-- consent_records: append-only marketing-consent events, one row per
-- opt-in / opt-out. The latest row per (tenant, customer, channel,
-- purpose) is the customer's current consent; nothing is ever updated
-- in place. channel NULL = every channel (a global opt-out beats a
-- channel-specific opt-in unless the latter is newer).
-- The promotional door (ConversationService.add_promotional_message)
-- refuses the send unless the latest record is an opt-in; no record
-- on file also refuses. Transactional messages (booking
-- confirmations, reminders, replies in an open conversation) never
-- consult this table.

CREATE TABLE IF NOT EXISTS consent_records (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL,
    customer_id UUID NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    channel VARCHAR(31),
    purpose VARCHAR(63) NOT NULL DEFAULT 'marketing',
    status VARCHAR(15) NOT NULL,
    source VARCHAR(63),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_consent_records_lookup
    ON consent_records (tenant_id, customer_id, purpose, channel, created_at DESC);
