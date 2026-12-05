-- 011_sync_delta.sql — desktop offline sync: delta watermarks, outbox
-- replay keys, delete tombstones (2026-12-05).
--
-- Apply to Supabase before/after deploy. The app also backfills the
-- new columns idempotently at startup (app/core/db.py
-- _DASHBOARD_COLUMNS) and creates the sync_deletions table via
-- create_all in init_db(), so a deploy without running this file still
-- boots — but run the migration as the source of truth.
--
-- * clinic_agent_jobs.updated_at / messages.updated_at /
--   tenant_users.updated_at: those rows change in place (job status,
--   message delivery status, staff role), so the desktop delta sync
--   (GET /api/sync/delta, ?since= on the list endpoints) needs a
--   moving watermark there. Existing rows get NULL until their first
--   update — a delta pull with no `since` is a full pull, so nothing
--   is lost.
-- * idempotency keys (patients, clinic_services, doctors,
--   waitlist_entries, messages, appointments.patch_idempotency_key):
--   the desktop outbox replay keys. Each create endpoint looks the key
--   up before inserting and returns the existing row on a replay; the
--   partial unique index is the backstop for a race that slips past
--   the lookup. appointments.patch_idempotency_key holds the key of
--   the last PATCH /api/appointments/{id} call (one key per PATCH).
-- * sync_deletions: tombstones for hard deletes. Services, doctors,
--   staff memberships and invitations are hard-deleted, so a `since`
--   filter alone can never surface them; every delete path inserts
--   one row here in the same transaction as the delete (see
--   clinic/models.py record_sync_deletion). A deleted row that is
--   later re-created gets a NEW id, so the unique
--   (tenant_id, resource, resource_id) can never collide with a live
--   row.
--
-- Apply with: psql "$DATABASE_URL" -f 011_sync_delta.sql

ALTER TABLE clinic_agent_jobs
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);
ALTER TABLE tenant_users
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE patients
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);
ALTER TABLE clinic_services
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);
ALTER TABLE doctors
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);
ALTER TABLE appointments
    ADD COLUMN IF NOT EXISTS patch_idempotency_key VARCHAR(128);
ALTER TABLE waitlist_entries
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);

CREATE UNIQUE INDEX IF NOT EXISTS uq_patients_idempotency_key
    ON patients (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_clinic_services_idempotency_key
    ON clinic_services (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_doctors_idempotency_key
    ON doctors (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_waitlist_entries_idempotency_key
    ON waitlist_entries (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_idempotency_key
    ON messages (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS sync_deletions (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	resource VARCHAR(31) NOT NULL,
	resource_id UUID NOT NULL,
	deleted_at TIMESTAMP WITH TIME ZONE NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (tenant_id, resource, resource_id),
	FOREIGN KEY (tenant_id) REFERENCES tenants (id)
);
CREATE INDEX IF NOT EXISTS ix_sync_deletions_tenant_deleted
    ON sync_deletions (tenant_id, deleted_at);
