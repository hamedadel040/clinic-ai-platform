-- 001_init.sql — clinic platform schema, generated 2026-12-05
-- Generated from services/backend models (app.core.db.Base.metadata).
-- Apply with: psql "$DATABASE_URL" -f 001_init.sql
-- or via the Supabase Management API database/query endpoint.


CREATE TABLE idempotency_keys (
	id UUID NOT NULL, 
	tenant_id UUID, 
	scope VARCHAR(255) NOT NULL, 
	key VARCHAR(255) NOT NULL, 
	response JSON NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_idempotency_scope_key UNIQUE (scope, key)
);


CREATE TABLE inbound_message_dedupe (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	channel_account_id VARCHAR(255) NOT NULL, 
	external_message_id VARCHAR(255) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_inbound_dedupe_tenant_account_message UNIQUE (tenant_id, channel_account_id, external_message_id)
);


CREATE TABLE tenant_users (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	role_code VARCHAR(63), 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_tenant_users_tenant_user UNIQUE (tenant_id, user_id)
);


CREATE TABLE tenants (
	id UUID NOT NULL, 
	name VARCHAR(255), 
	lifecycle_state VARCHAR(31) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);


CREATE TABLE users (
	id UUID NOT NULL, 
	email VARCHAR(255), 
	is_active BOOLEAN NOT NULL, 
	auth_version INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);


CREATE TABLE audit_logs (
	id UUID NOT NULL, 
	actor_user_id UUID, 
	action VARCHAR(127) NOT NULL, 
	resource_type VARCHAR(63) NOT NULL, 
	resource_id VARCHAR(255) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE clinics (
	id UUID NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	specialty VARCHAR(31) NOT NULL, 
	timezone VARCHAR(63) NOT NULL, 
	currency VARCHAR(7) NOT NULL, 
	dialect VARCHAR(15) NOT NULL, 
	response_language VARCHAR(7) NOT NULL, 
	greeting VARCHAR(512), 
	persona_prompt TEXT, 
	show_prices BOOLEAN NOT NULL, 
	handoff_enabled BOOLEAN NOT NULL, 
	deposit_policy JSON, 
	working_hours JSON NOT NULL, 
	branches JSON NOT NULL, 
	insurance JSON NOT NULL, 
	payment_methods JSON NOT NULL, 
	policies JSON NOT NULL, 
	status VARCHAR(15) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_clinics_tenant UNIQUE (tenant_id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE conversation_agent_states (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	state JSON NOT NULL, 
	shown_services JSON NOT NULL, 
	sent_media JSON NOT NULL, 
	pending_booking JSON, 
	last_appointment_id UUID, 
	state_version INTEGER NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_state_tenant_conversation UNIQUE (tenant_id, conversation_id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE customers (
	id UUID NOT NULL, 
	name VARCHAR(255), 
	phone VARCHAR(31), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE handovers (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	reason VARCHAR(63) NOT NULL, 
	note TEXT, 
	status VARCHAR(31) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE integrations (
	id UUID NOT NULL, 
	provider VARCHAR(63) NOT NULL, 
	kind VARCHAR(31) NOT NULL, 
	status VARCHAR(31) NOT NULL, 
	credentials JSON NOT NULL, 
	config JSON NOT NULL, 
	webhook_health JSON NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE message_templates (
	id UUID NOT NULL, 
	name VARCHAR(127) NOT NULL, 
	status VARCHAR(15) DEFAULT 'draft' NOT NULL, 
	language VARCHAR(15) DEFAULT 'ar' NOT NULL, 
	body_text TEXT NOT NULL, 
	variables JSONB DEFAULT '[]' NOT NULL, 
	provider VARCHAR(31) DEFAULT 'whatsapp' NOT NULL, 
	provider_template_id VARCHAR(127), 
	version INTEGER NOT NULL, 
	category VARCHAR(15), 
	components JSONB DEFAULT '[]' NOT NULL, 
	rejection_reason TEXT, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_templates_tenant_name_lang UNIQUE (tenant_id, name, language), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE outbox_events (
	id UUID NOT NULL, 
	aggregate_type VARCHAR(63) NOT NULL, 
	aggregate_id UUID NOT NULL, 
	event_type VARCHAR(127) NOT NULL, 
	payload JSON NOT NULL, 
	producer VARCHAR(63), 
	processed_at TIMESTAMP WITH TIME ZONE, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE page_activity (
	id UUID NOT NULL, 
	channel VARCHAR(31) NOT NULL, 
	kind VARCHAR(31) NOT NULL, 
	object_id VARCHAR(127) NOT NULL, 
	parent_id VARCHAR(127), 
	actor_name VARCHAR(255), 
	actor_id VARCHAR(127), 
	summary TEXT NOT NULL, 
	payload JSONB, 
	occurred_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	read_at TIMESTAMP WITH TIME ZONE, 
	dedup_key VARCHAR(255) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_page_activity_tenant_dedup UNIQUE (tenant_id, dedup_key), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE phone_numbers (
	id UUID NOT NULL, 
	number VARCHAR(20) NOT NULL, 
	provider VARCHAR(31) NOT NULL, 
	status VARCHAR(15) DEFAULT 'pending' NOT NULL, 
	display_name VARCHAR(127), 
	voice_url TEXT, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_phone_numbers_tenant_number UNIQUE (tenant_id, number), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE social_posts (
	id UUID NOT NULL, 
	platform VARCHAR(31) NOT NULL, 
	post_id VARCHAR(127) NOT NULL, 
	caption TEXT, 
	media_url TEXT, 
	thumbnail_url TEXT, 
	media_type VARCHAR(24), 
	permalink TEXT, 
	like_count INTEGER DEFAULT '0' NOT NULL, 
	comments_count INTEGER DEFAULT '0' NOT NULL, 
	shares_count INTEGER DEFAULT '0' NOT NULL, 
	comments_enabled BOOLEAN DEFAULT 'true' NOT NULL, 
	posted_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	synced_at TIMESTAMP WITH TIME ZONE, 
	publish_status VARCHAR(15), 
	publish_error TEXT, 
	insights JSONB, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_social_posts_tenant_platform_post UNIQUE (tenant_id, platform, post_id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE webhook_events (
	id UUID NOT NULL, 
	provider VARCHAR(63) NOT NULL, 
	event_type VARCHAR(127), 
	processing_status VARCHAR(31) NOT NULL, 
	attempts INTEGER NOT NULL, 
	payload JSON NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE whatsapp_contact_tombstones (
	id UUID NOT NULL, 
	phone_number_id VARCHAR(32) NOT NULL, 
	external_id VARCHAR(64) NOT NULL, 
	removed_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_whatsapp_contact_tombstones_tenant_number_handle UNIQUE (tenant_id, phone_number_id, external_id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE whatsapp_sync_runs (
	id UUID NOT NULL, 
	phone_number_id VARCHAR(32) NOT NULL, 
	waba_id VARCHAR(32), 
	sync_type VARCHAR(31) NOT NULL, 
	onboarding_epoch VARCHAR(64) NOT NULL, 
	state VARCHAR(31) DEFAULT 'pending' NOT NULL, 
	request_id VARCHAR(255), 
	requested_at TIMESTAMP WITH TIME ZONE, 
	deadline_at TIMESTAMP WITH TIME ZONE, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	progress INTEGER DEFAULT '0' NOT NULL, 
	phases JSONB DEFAULT '{}' NOT NULL, 
	chunks_seen INTEGER DEFAULT '0' NOT NULL, 
	messages_stored INTEGER DEFAULT '0' NOT NULL, 
	error TEXT, 
	attempts INTEGER DEFAULT '0' NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_whatsapp_sync_runs_tenant_number_type_epoch UNIQUE (tenant_id, phone_number_id, sync_type, onboarding_epoch), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE clinic_knowledge_items (
	id UUID NOT NULL, 
	clinic_id UUID, 
	title VARCHAR(255) NOT NULL, 
	content TEXT NOT NULL, 
	source_type VARCHAR(31) NOT NULL, 
	source_ref VARCHAR(63), 
	visibility VARCHAR(31) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE clinic_playbooks (
	id UUID NOT NULL, 
	clinic_id UUID, 
	title VARCHAR(255) NOT NULL, 
	problem TEXT NOT NULL, 
	steps JSON NOT NULL, 
	escalate_when TEXT, 
	is_active BOOLEAN NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE clinic_services (
	id UUID NOT NULL, 
	clinic_id UUID NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	description TEXT, 
	price NUMERIC(14, 2), 
	duration_minutes INTEGER NOT NULL, 
	prep_instructions TEXT, 
	aftercare TEXT, 
	doctor_ids JSON NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	photo_keys JSON NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE conversations (
	id UUID NOT NULL, 
	customer_id UUID NOT NULL, 
	channel VARCHAR(31) NOT NULL, 
	status VARCHAR(31) DEFAULT 'open' NOT NULL, 
	last_message_at TIMESTAMP WITH TIME ZONE, 
	last_customer_message_at TIMESTAMP WITH TIME ZONE, 
	messaging_policy_state VARCHAR(31) DEFAULT 'open' NOT NULL, 
	unread_count INTEGER DEFAULT '0' NOT NULL, 
	assignee_user_id UUID, 
	pinned_at TIMESTAMP WITH TIME ZONE, 
	muted_until TIMESTAMP WITH TIME ZONE, 
	archived_at TIMESTAMP WITH TIME ZONE, 
	marked_unread BOOLEAN DEFAULT 'false' NOT NULL, 
	deleted_at TIMESTAMP WITH TIME ZONE, 
	deleted_by UUID, 
	deletion_reason VARCHAR(512), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id) ON DELETE CASCADE, 
	FOREIGN KEY(assignee_user_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE customer_identities (
	id UUID NOT NULL, 
	customer_id UUID NOT NULL, 
	channel VARCHAR(31) NOT NULL, 
	external_id VARCHAR(255), 
	extra JSON NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_customer_identities_tenant_channel_ext UNIQUE (tenant_id, channel, external_id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE doctors (
	id UUID NOT NULL, 
	clinic_id UUID NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	title VARCHAR(127), 
	specialty VARCHAR(127), 
	working_hours JSON NOT NULL, 
	days_off JSON NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE patients (
	id UUID NOT NULL, 
	clinic_id UUID, 
	phone VARCHAR(31) NOT NULL, 
	name VARCHAR(255), 
	visits INTEGER NOT NULL, 
	last_visit TIMESTAMP WITH TIME ZONE, 
	notes TEXT, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_patients_tenant_phone UNIQUE (tenant_id, phone), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE social_comments (
	id UUID NOT NULL, 
	platform VARCHAR(31) NOT NULL, 
	comment_id VARCHAR(127) NOT NULL, 
	post_id VARCHAR(127), 
	parent_comment_id VARCHAR(127), 
	author_ref VARCHAR(127), 
	author_name VARCHAR(255), 
	body TEXT, 
	permalink TEXT, 
	like_count INTEGER DEFAULT '0' NOT NULL, 
	page_liked BOOLEAN DEFAULT 'false' NOT NULL, 
	commented_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	status VARCHAR(15) DEFAULT 'visible' NOT NULL, 
	customer_id UUID, 
	username VARCHAR(255), 
	is_page_reply BOOLEAN DEFAULT 'false' NOT NULL, 
	replied_at TIMESTAMP WITH TIME ZONE, 
	private_replied_at TIMESTAMP WITH TIME ZONE, 
	hidden_at TIMESTAMP WITH TIME ZONE, 
	moderated_by UUID, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_social_comments_tenant_platform_comment UNIQUE (tenant_id, platform, comment_id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE template_approvals (
	id UUID NOT NULL, 
	template_id UUID NOT NULL, 
	status VARCHAR(15) DEFAULT 'submitted' NOT NULL, 
	rejection_reason TEXT, 
	reviewer VARCHAR(63), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(template_id) REFERENCES message_templates (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE ai_sessions (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	model VARCHAR(127), 
	context JSONB DEFAULT '{}' NOT NULL, 
	token_usage JSONB DEFAULT '{}' NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE appointments (
	id UUID NOT NULL, 
	clinic_id UUID NOT NULL, 
	patient_phone VARCHAR(31) NOT NULL, 
	patient_name VARCHAR(255), 
	doctor_id UUID, 
	doctor_name VARCHAR(255), 
	service_id UUID, 
	service_name VARCHAR(255), 
	price NUMERIC(14, 2), 
	starts_at TIMESTAMP WITH TIME ZONE, 
	ends_at TIMESTAMP WITH TIME ZONE, 
	status VARCHAR(31) NOT NULL, 
	source VARCHAR(31) NOT NULL, 
	notes TEXT, 
	conversation_id UUID, 
	preferred_time VARCHAR(255), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(doctor_id) REFERENCES doctors (id) ON DELETE SET NULL, 
	FOREIGN KEY(service_id) REFERENCES clinic_services (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE assignments (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	assigned_to_user_id UUID, 
	assigned_by_user_id UUID, 
	status VARCHAR(15) DEFAULT 'active' NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(assigned_to_user_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(assigned_by_user_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE calls (
	id UUID NOT NULL, 
	conversation_id UUID, 
	phone_number_id UUID, 
	direction VARCHAR(15) NOT NULL, 
	from_number VARCHAR(20) NOT NULL, 
	to_number VARCHAR(20) NOT NULL, 
	status VARCHAR(15) DEFAULT 'ringing' NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	answered_at TIMESTAMP WITH TIME ZONE, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	duration_seconds INTEGER, 
	provider_call_id VARCHAR(255), 
	recording_url TEXT, 
	transcript TEXT, 
	transcript_status VARCHAR(15), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE SET NULL, 
	FOREIGN KEY(phone_number_id) REFERENCES phone_numbers (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE messages (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	channel VARCHAR(31), 
	direction VARCHAR(15) NOT NULL, 
	sender_type VARCHAR(15) NOT NULL, 
	sender_user_id UUID, 
	channel_message_id VARCHAR(255), 
	body TEXT, 
	media_url TEXT, 
	media_type VARCHAR(31), 
	content_type VARCHAR(31) DEFAULT 'text' NOT NULL, 
	reply_to_message_id UUID, 
	edited BOOLEAN DEFAULT 'false' NOT NULL, 
	deleted BOOLEAN DEFAULT 'false' NOT NULL, 
	provider_metadata JSONB DEFAULT '{}' NOT NULL, 
	template_name VARCHAR(127), 
	template_vars JSONB DEFAULT '{}' NOT NULL, 
	payload JSONB DEFAULT '{}' NOT NULL, 
	status VARCHAR(15) DEFAULT 'received' NOT NULL, 
	error TEXT, 
	deleted_at TIMESTAMP WITH TIME ZONE, 
	deleted_by UUID, 
	deletion_reason VARCHAR(512), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_messages_tenant_channel_message_id UNIQUE (tenant_id, channel_message_id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(sender_user_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(reply_to_message_id) REFERENCES messages (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE sla_events (
	id UUID NOT NULL, 
	conversation_id UUID NOT NULL, 
	kind VARCHAR(31) NOT NULL, 
	status VARCHAR(31) NOT NULL, 
	deadline_at TIMESTAMP WITH TIME ZONE, 
	met_at TIMESTAMP WITH TIME ZONE, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE waitlist_entries (
	id UUID NOT NULL, 
	clinic_id UUID NOT NULL, 
	patient_phone VARCHAR(31) NOT NULL, 
	patient_name VARCHAR(255), 
	service_id UUID, 
	doctor_id UUID, 
	preferred_date DATE, 
	status VARCHAR(31) NOT NULL, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(service_id) REFERENCES clinic_services (id) ON DELETE SET NULL, 
	FOREIGN KEY(doctor_id) REFERENCES doctors (id) ON DELETE SET NULL, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE attachments (
	id UUID NOT NULL, 
	conversation_id UUID, 
	message_id UUID, 
	storage_key VARCHAR(512), 
	provider_url TEXT, 
	mime_type VARCHAR(127), 
	size INTEGER, 
	checksum VARCHAR(128), 
	width INTEGER, 
	height INTEGER, 
	duration INTEGER, 
	scan_status VARCHAR(15) DEFAULT 'pending' NOT NULL, 
	processing_status VARCHAR(15) DEFAULT 'pending' NOT NULL, 
	transcription_status VARCHAR(15), 
	transcript_id UUID, 
	transcript_text TEXT, 
	language VARCHAR(15), 
	kind VARCHAR(15), 
	filename VARCHAR(255), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES conversations (id) ON DELETE SET NULL, 
	FOREIGN KEY(message_id) REFERENCES messages (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE call_legs (
	id UUID NOT NULL, 
	call_id UUID NOT NULL, 
	leg_type VARCHAR(15) NOT NULL, 
	from_number VARCHAR(20) NOT NULL, 
	to_number VARCHAR(20) NOT NULL, 
	status VARCHAR(15) DEFAULT 'ringing' NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	answered_at TIMESTAMP WITH TIME ZONE, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	duration_seconds INTEGER, 
	provider_leg_id VARCHAR(255), 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(call_id) REFERENCES calls (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE call_sessions (
	id UUID NOT NULL, 
	call_id UUID NOT NULL, 
	agent_id UUID, 
	ivr_flow_id UUID, 
	status VARCHAR(15) DEFAULT 'active' NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	tenant_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	workspace_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(call_id) REFERENCES calls (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);


CREATE TABLE clinic_agent_jobs (
	id UUID NOT NULL, 
	clinic_id UUID NOT NULL, 
	kind VARCHAR(31) NOT NULL, 
	appointment_id UUID, 
	patient_phone VARCHAR(31) NOT NULL, 
	run_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	status VARCHAR(31) NOT NULL, 
	payload JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	tenant_id UUID NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(clinic_id) REFERENCES clinics (id) ON DELETE CASCADE, 
	FOREIGN KEY(appointment_id) REFERENCES appointments (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);
