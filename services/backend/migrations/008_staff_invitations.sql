-- 008_staff_invitations.sql — emailed staff invitations (2026-12-05)
-- * staff_invitations: one row per invited email per tenant. The
--   invitee accepts it on the dashboard's /register?invite=<token>
--   page, which creates (or links) their account and adds the
--   tenant_users membership with the invited role (manager/reception —
--   never owner, never platform admin). Only the token's SHA-256 hash
--   is stored, never the token; a pending invitation expires after
--   7 days. One pending invitation per (tenant, email): re-inviting
--   the same address refreshes the token instead of duplicating.
-- Apply with: psql "$DATABASE_URL" -f 008_staff_invitations.sql
-- (Local dev / Railway: app.core.db.init_db() creates the new table
-- via Base.metadata.create_all, so a deploy without running this
-- file still works — the migration remains the source of truth.)

CREATE TABLE IF NOT EXISTS staff_invitations (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	clinic_id UUID NOT NULL,
	email VARCHAR(255) NOT NULL,
	role_code VARCHAR(63) NOT NULL DEFAULT 'reception',
	token_hash VARCHAR(255) NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	accepted_at TIMESTAMP WITH TIME ZONE,
	invited_by_user_id UUID,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (tenant_id, email),
	FOREIGN KEY (tenant_id) REFERENCES tenants (id),
	FOREIGN KEY (clinic_id) REFERENCES clinics (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_staff_invitations_tenant ON staff_invitations(tenant_id);
CREATE INDEX IF NOT EXISTS ix_staff_invitations_token_hash ON staff_invitations(token_hash);
