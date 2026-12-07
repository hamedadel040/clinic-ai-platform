-- 017_idempotency_index_excludes_cancelled.sql — live bug 2026-12-07
-- (trace 7ac98fa1): a deliberate confirmation failed with "slot_taken"
-- even though the slot was free.
--
-- The draft idempotency key is deterministic (same proposal → same
-- key), and the earlier Category 4 test booking for the same slot
-- (4a6253c1, Tue 8 Dec 9:00 AM) was cancelled but still carried that
-- key. The uq_appointments_idempotency_key unique index was partial
-- only on idempotency_key IS NOT NULL, so the cancelled row still
-- collided with the new insert; the IntegrityError handler reported
-- the collision as slot_taken.
--
-- The index is now partial on the slot-occupying statuses too — the
-- same set as uq_appointments_doctor_slot (confirmed, requested) —
-- so a cancelled row no longer blocks a re-booking with the same key.
-- The new predicate is strictly narrower than the old one, so no
-- existing row can violate it (the old index already forbade two
-- rows — of any status — sharing one key).
--
-- Apply with: psql "$DATABASE_URL" -f 017_idempotency_index_excludes_cancelled.sql
-- or via the Supabase Management API database/query endpoint.

DROP INDEX IF EXISTS uq_appointments_idempotency_key;

CREATE UNIQUE INDEX IF NOT EXISTS uq_appointments_idempotency_key
    ON appointments (clinic_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL
      AND status IN ('confirmed', 'requested');
