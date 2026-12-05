-- 013_job_claim_idempotency.sql — P1-5: duplicate job messages.
-- (Renumbered from 011 in the review-2-fixes assembly:
-- 011_consent_records.sql already held 011, and 012 is taken by the
-- parallel webhook-event-columns fix. Both 011s were already applied
-- to Supabase with IF NOT EXISTS guards, so no re-run is needed.)
--
-- Two concurrent cron runs could select the same pending job and each
-- queue its reminder, so one patient got the message twice.
-- * clinic_agent_jobs.claimed_at: the claim-lease stamp. The runner
--   claims a job with one atomic UPDATE ... WHERE status='pending'
--   (see app/routers/dashboard.py claim_job) that sets status='running'
--   + claimed_at=now; a job still 'running' past the 10-minute lease
--   belongs to a runner that died mid-run and may be reclaimed.
-- * messages.idempotency_key + partial unique index: the queued message
--   carries ``job:<job id>``, so even if a claim race slips through
--   (a lease expiring mid-run) the second insert is refused instead of
--   queueing a duplicate.
--
-- Apply with: psql "$DATABASE_URL" -f 011_job_claim_idempotency.sql
-- or via the Supabase Management API database/query endpoint.
-- DO NOT skip this on Supabase: the app backfills the two columns at
-- startup (app/core/db.py _DASHBOARD_COLUMNS) and create_all creates
-- the index on a fresh database, so a deploy without this file still
-- boots — but the unique index is the hard guarantee, and it only
-- exists on an existing database once this migration has run.

ALTER TABLE clinic_agent_jobs
    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;

ALTER TABLE messages
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128);

CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_tenant_idempotency_key
    ON messages (tenant_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
