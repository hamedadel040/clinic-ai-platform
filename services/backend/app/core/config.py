"""Settings — local shim of the platform's ``app.core.config``.

A single pydantic-settings ``Settings`` object. Every attribute the copied
inbox code reads (``settings.<name>`` / ``get_settings().<name>``) is
declared here with a safe local default, plus the settings this assembly
adds (database, LLM client, storage, dev mode). Real secrets come from
environment variables or a local ``.env`` file (see ``.env.example``);
nothing secret is bundled.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- this assembly -------------------------------------------------
    # Empty = local SQLite file ``var/clinic.db`` under the backend root.
    database_url: str = ""
    # Path to a PEM CA bundle used to verify the Postgres server's TLS
    # certificate (in addition to the system CA store). Empty = the
    # bundled Supabase roots (app/core/certs/supabase-ca.pem) for
    # Supabase hosts, system store only otherwise. Set this after a
    # Supabase root rotation, before the bundle is re-pinned. A missing
    # or unreadable file fails startup instead of connecting unverified.
    database_ssl_ca_file: str = ""
    # HMAC secret for the dev auth tokens (stream + webchat visitor tokens).
    # MUST be set to a long random value outside local dev.
    auth_secret: str = "dev-only-change-me"
    # Dev mode enables the /auth/dev-token helper. Never True in production.
    dev_mode: bool = False
    # Shared secret protecting POST /api/jobs/run (the external cron entry
    # point, audit P0-3). Empty = the endpoint answers 503, never runs jobs.
    jobs_run_secret: str = ""
    # WhatsApp delivery worker - env activation only; see
    # .env.example for where each value comes from.
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_graph_base_url: str = "https://graph.facebook.com/v27.0"
    worker_drain_limit: int = 25
    # Shared secret for direct server-to-server calls to POST
    # /agent/clinic/chat and POST /agent/clinic/handback
    # (``X-Agent-Service-Token`` header, constant-time compare).
    # Empty = service-token auth disabled; those endpoints then accept
    # only staff Bearer tokens. The webhook path and the dashboard
    # simulator never call these endpoints over HTTP (both run the turn
    # in-process), so no legitimate caller needs this unset. Never
    # expose this value to clients or the dashboard.
    agent_service_token: str = ""
    # Tenant used when a request carries no X-Tenant-Id header (local dev).
    default_tenant_id: str = "00000000-0000-0000-0000-000000000001"
    # Create all tables on startup (SQLite dev convenience; harmless on an
    # empty Postgres schema, but use real migrations there — see README).
    auto_create_tables: bool = True
    # --- object storage (Supabase Storage, private bucket) --------------
    # All three set = patient files live in the private Supabase bucket
    # (SupabaseStorage) with short-lived signed URLs; any of them empty =
    # the local dev fallback (var/media) stays active. No keys in code —
    # the service-role key comes only from the environment.
    # STORAGE_SUPABASE_URL: the project URL, e.g. https://<ref>.supabase.co
    #   (Supabase dashboard → Project Settings → API → Project URL).
    # STORAGE_SUPABASE_SERVICE_ROLE_KEY: the service_role key (same page →
    #   Project API keys → service_role; it bypasses RLS, so keep it secret
    #   and never ship it to a browser — the bucket stays private).
    # STORAGE_SUPABASE_BUCKET: the private bucket name (create it in
    #   Supabase dashboard → Storage → New bucket, Private, e.g.
    #   "clinic-files").
    storage_supabase_url: str = ""
    storage_supabase_service_role_key: str = ""
    storage_supabase_bucket: str = ""
    # Default lifetime of a signed URL (seconds); per-call expires_in wins.
    storage_signed_url_ttl_seconds: int = 3600
    # Empty = ``var/media`` under the backend root.
    storage_local_root: str = ""
    # First-response SLA clock for the inbox read model (minutes).
    sla_first_response_minutes: int = 60

    # --- LLM client (clinic agent) --------------------------------------
    # OpenAI-compatible chat-completions endpoint. Empty = no model client
    # configured; the agent chat endpoint answers 503 until these are set.
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 45.0
    # --- Anthropic (direct Messages API) --------------------------------
    # Direct Claude access: set ANTHROPIC_API_KEY and the agent can call
    # api.anthropic.com directly for claude-* models. Empty = no direct
    # Anthropic client; Claude models then go through the gateway
    # (LLM_BASE_URL) like any other model — the Vercel AI Gateway
    # serves them under their anthropic/ ids.
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com"
    # Max output tokens per model call (Anthropic requires max_tokens).
    llm_max_tokens: int = 4096

    # --- staff-invitation / password-reset mailer (SMTP) ----------------
    # Plain SMTP, stdlib only — see app/core/mailer.py. Empty SMTP_HOST
    # (or empty DASHBOARD_URL) = mailer disabled: forgot-password still
    # stores the token and still answers {ok: true}, it just cannot
    # deliver the link; invitations are still created and listed, but
    # no email is sent and the API says so (``mailer_configured: false``
    # + the invite link to share by hand). SMTP_FROM defaults to
    # SMTP_USERNAME when empty.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_from: str = ""
    # Public base URL of the dashboard (no trailing slash), e.g.
    # e.g. https://clinic-ai-platform.vercel.app — the reset email
    # links to {dashboard_url}/reset-password?token=<token> and
    # invitation emails link to {dashboard_url}/register?invite=<token>.
    dashboard_url: str = ""

    # --- settings the copied inbox code reads ---------------------------
    media_scanner_configured: bool = False
    media_scanner_host: str = "127.0.0.1"
    media_scanner_port: int = 8080
    instagram_verify_token: str = ""
    instagram_app_secret: str = ""
    messenger_verify_token: str = ""
    messenger_app_secret: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    telegram_webhook_secret: str = ""
    email_webhook_secret: str = ""
    meta_app_id: str = ""
    stt_base_url: str = ""
    stt_api_key: str = ""
    tts_base_url: str = ""
    tts_api_key: str = ""
    ai_stt_model: str = ""
    ai_tts_model: str = ""
    ai_tts_voice: str = ""
    ai_stt_cost_per_minute: float = 0.0
    worker_max_attempts: int = 5


settings = Settings()


def get_settings() -> Settings:
    """Return the process-wide settings object."""
    return settings
