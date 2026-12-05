-- 003_agent_brain.sql — double-booking backstop (agent-brain branch, 2026-12-05)
-- One confirmed/requested appointment per (clinic, doctor, start time).
-- The advisory lock in the booking tools serializes the check+insert;
-- this index is the hard guarantee when two turns slip through anyway.
-- Requests with no slot (starts_at NULL) never collide.
-- Apply with: psql "$DATABASE_URL" -f 003_agent_brain.sql
-- or via the Supabase Management API database/query endpoint.

CREATE UNIQUE INDEX IF NOT EXISTS uq_appointments_doctor_slot
	ON appointments (clinic_id, doctor_id, starts_at)
	WHERE status IN ('confirmed', 'requested') AND starts_at IS NOT NULL;
