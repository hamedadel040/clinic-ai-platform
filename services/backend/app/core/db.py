"""Database — local shim of the platform's ``app.core.db``.

Provides ``Base`` (the declarative base every model in this assembly
registers on), ``SessionLocal`` (async session factory, lazily bound), and
``bind_tenant`` (tenant GUC on Postgres; a no-op with a contextvar on
SQLite, where tenancy is enforced by the explicit ``tenant_id`` predicates
in the copied code).

SQLite dev note: the copied inbox models use Postgres-only column types
(``UUID``, ``JSONB``). They are compiled to ``CHAR(32)`` / ``JSON`` on
SQLite below so ``create_all`` and ORM reads/writes work locally. The raw
SQL in the inbox read model (``inbox.py``: ``->>``, ``timestamptz`` casts,
``LATERAL``) is Postgres-only and needs a real Postgres database — see
README.
"""

from __future__ import annotations

import contextvars
import uuid
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

_BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent

# Bundled Supabase Postgres root CAs (see certs/supabase-ca.pem for
# provenance + fingerprints). Supabase signs its database certificates
# with its own private root, which is in no public CA bundle — the system
# store alone cannot verify it, so the roots are pinned here.
_SUPABASE_CA_PATH = Path(__file__).resolve().parent / "certs" / "supabase-ca.pem"

# SHA-256 (DER) fingerprints of the two pinned Supabase roots, also
# asserted by tests/test_db_ssl.py. Trust is pinned by fingerprint, not
# by name: both roots share CN "Supabase Root 2021 CA" but have different
# keys (Supabase rotated the root key 2025-09-03).
SUPABASE_CA_FINGERPRINTS = (
    "807025ad50d4ed219d2c9c7d299c004f824eb00cf7f65afef607d07b72e6cafa",  # prod-ca-2021
    "5f9b77951a7aa1303f9b58eea9bfa89e358cfdc15f9786ff10d4930a722c9ae2",  # prod-ca-2025
)

# The tenant bound to the current task (used by bind_tenant; the copied
# code enforces tenancy with explicit predicates, this is bookkeeping).
_current_tenant_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_tenant_id", default=None
)


class Base(DeclarativeBase):
    """Declarative base shared by the inbox, identity, platform and clinic models."""


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):  # noqa: ANN001, ANN202
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _compile_uuid_sqlite(element, compiler, **kw):  # noqa: ANN001, ANN202
    # The postgresql UUID type's own bind/result processors still run, so
    # uuid objects round-trip through the 32-char hex form.
    return "CHAR(32)"


def _default_database_url() -> str:
    path = _BACKEND_ROOT / "var" / "clinic.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{path}"


_engine = None
_sessionmaker = None


def _is_supabase_host(host: str | None) -> bool:
    """True for Supabase Postgres hosts (direct + pooler)."""
    if not host:
        return False
    host = host.lower().rstrip(".")
    return host.endswith(".supabase.co") or host.endswith(".pooler.supabase.com")


def build_ssl_context(database_url: str) -> "ssl.SSLContext":
    """Build the TLS context for a Postgres connection — verification ON.

    Always ``CERT_REQUIRED`` with hostname checking: the server's
    certificate chain must verify and its SAN must match the host, so a
    man-in-the-middle cannot impersonate the database. There is no
    unverified fallback anywhere in this module.

    Trust store = the system CA bundle *plus* the Supabase roots:

    * Supabase Postgres (direct ``db.<ref>.supabase.co`` and pooler
      ``*.pooler.supabase.com``) presents a chain ending in Supabase's
      private ``Supabase Root 2021 CA``, which no public CA bundle
      contains. Without the pinned roots every connect fails with
      ``SELF_SIGNED_CERT_IN_CHAIN`` — that is what the old
      verification-disabled workaround was papering over. The roots are bundled
      at ``app/core/certs/supabase-ca.pem`` (provenance + fingerprints
      in that file) and loaded only for Supabase hosts.
    * Any other Postgres host verifies against the system CA bundle
      alone, so a future move to a publicly-signed database needs no
      code change.

    ``DATABASE_SSL_CA_FILE`` (settings ``database_ssl_ca_file``) may
    point at an operator-provided PEM bundle instead of the bundled one
    — e.g. after a Supabase root rotation, before the bundle is
    re-pinned. A missing or unreadable CA file raises instead of
    connecting unverified (fail closed).
    """
    import ssl
    from urllib.parse import urlparse

    ctx = ssl.create_default_context()
    # Explicit, not just inherited from create_default_context(): these
    # two lines are the security property, and tests pin them.
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED

    host = urlparse(database_url).hostname
    ca_file = get_settings().database_ssl_ca_file or ""
    if ca_file:
        ca_path = Path(ca_file)
        if not ca_path.is_file():
            raise RuntimeError(
                f"DATABASE_SSL_CA_FILE points at a missing file: {ca_file!r}; "
                "refusing to connect to Postgres without a verifiable CA bundle."
            )
        try:
            ctx.load_verify_locations(cafile=str(ca_path))
        except ssl.SSLError as exc:
            raise RuntimeError(
                f"DATABASE_SSL_CA_FILE is not a readable CA bundle: {ca_file!r}"
            ) from exc
    elif _is_supabase_host(host):
        if not _SUPABASE_CA_PATH.is_file():
            raise RuntimeError(
                f"Bundled Supabase CA missing: {_SUPABASE_CA_PATH}; refusing to "
                "connect to Postgres without a verifiable CA bundle."
            )
        try:
            ctx.load_verify_locations(cafile=str(_SUPABASE_CA_PATH))
        except ssl.SSLError as exc:
            raise RuntimeError(
                f"Bundled Supabase CA is not a readable CA bundle: {_SUPABASE_CA_PATH}"
            ) from exc
    return ctx


def get_engine():
    """Lazily create the async engine from settings (or the local SQLite file)."""
    global _engine
    if _engine is None:
        url = get_settings().database_url or _default_database_url()
        # Postgres (e.g. Supabase) requires TLS. asyncpg takes an SSLContext
        # via connect_args; keep the DATABASE_URL itself scheme-only
        # (postgresql+asyncpg://...) so no duplicate ssl kwarg is passed.
        # The context verifies the server (CERT_REQUIRED + hostname check)
        # against the system CA store plus the pinned Supabase roots —
        # see build_ssl_context().
        if url.startswith("sqlite"):
            connect_args = {"check_same_thread": False}
        elif url.startswith("postgresql"):
            connect_args = {"ssl": build_ssl_context(url)}
        else:
            connect_args = {}
        _engine = create_async_engine(url, connect_args=connect_args)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _sessionmaker


class _SessionLocal:
    """Callable session factory matching the platform's ``SessionLocal()`` use.

    ``async with SessionLocal() as session:`` works exactly as in the
    copied code; the engine is created on first use.
    """

    def __call__(self) -> AsyncSession:
        return get_sessionmaker()()


SessionLocal = _SessionLocal()


async def bind_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Bind the request's tenant to the session.

    On Postgres this sets the ``app.tenant_id`` GUC the platform's RLS
    policies read. On SQLite there is no GUC, so the tenant is recorded in
    a contextvar only — the copied code's explicit ``tenant_id`` predicates
    are what isolate tenants there.
    """
    _current_tenant_id.set(str(tenant_id))
    try:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(tenant_id)},
            )
    except Exception:
        # A failed GUC set must not fail ingest on a backend without it.
        pass


def current_tenant_id() -> str | None:
    """Tenant id bound by the last ``bind_tenant`` call on this task."""
    return _current_tenant_id.get()


async def init_db() -> None:
    """Create every table registered on ``Base.metadata`` (dev convenience)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_dashboard_columns)
        await conn.run_sync(_ensure_dashboard_indexes)


# Columns added after 001_init.sql (see migrations/002_dashboard_api.sql).
# ``create_all`` never adds a column to an existing table, so a database
# created before the dashboard API would otherwise select columns that do
# not exist. This adds them idempotently on startup (SQLite dev DB and
# Postgres alike); the SQL migration remains the source of truth for
# Supabase. DDL is deliberately plain (JSON/TEXT/BOOLEAN/TIMESTAMPTZ
# spell the same on both dialects for these columns).
_DASHBOARD_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("users", "full_name", "VARCHAR(255)"),
    ("users", "password_hash", "VARCHAR(255)"),
    ("users", "is_admin", "BOOLEAN DEFAULT FALSE"),
    ("users", "reset_token_hash", "VARCHAR(255)"),
    ("users", "reset_expires_at", "TIMESTAMPTZ"),
    ("clinics", "whatsapp_phone_number_id", "VARCHAR(64)"),
    ("clinics", "whatsapp_display", "VARCHAR(255)"),
    ("clinics", "booking_link_url", "TEXT"),
    ("clinics", "review_link", "TEXT"),
    ("clinics", "retention_days", "INTEGER DEFAULT 30"),
    ("clinics", "group_name", "VARCHAR(255)"),
    ("clinics", "size", "VARCHAR(15) DEFAULT 'solo'"),
    ("clinics", "plan", "VARCHAR(15) DEFAULT 'standard'"),
    ("clinics", "slug", "VARCHAR(64)"),
    ("clinics", "modules", "JSON DEFAULT '[]'"),
    ("clinics", "module_settings", "JSON DEFAULT '{}'"),
    ("clinics", "limits", "JSON DEFAULT '{}'"),
    ("clinics", "sheet_id", "VARCHAR(255)"),
    ("clinics", "storage_adapter", "VARCHAR(31) DEFAULT 'embedded'"),
    ("clinic_agent_jobs", "attempts", "INTEGER DEFAULT 0"),
    ("clinic_agent_jobs", "last_error", "TEXT"),
    # 013_job_claim_idempotency: the claim lease stamp (NULL unless the
    # job is currently claimed); the messages idempotency key (the unique
    # index on it is created by create_all from the model, and by
    # migrations/013_job_claim_idempotency.sql on Supabase).
    ("clinic_agent_jobs", "claimed_at", "TIMESTAMPTZ"),
    ("messages", "idempotency_key", "VARCHAR(128)"),
    ("audit_logs", "details", "TEXT"),
    # 004_agent_design_v2: idempotency key (item 4) + handover packet (item 5).
    ("appointments", "idempotency_key", "VARCHAR(128)"),
    ("handovers", "packet", "JSON"),
    # 005_llm_key_and_reschedule: reschedule idempotency key (the new
    # clinic_llm_keys table is created by create_all in init_db()).
    ("appointments", "reschedule_idempotency_key", "VARCHAR(128)"),
    # 006_claude_model: the clinic's own model choice (NULL = platform
    # default); see llm.MODEL_OPTIONS for the verified ids.
    ("clinics", "llm_model", "VARCHAR(128)"),
    # 007_country_dialect: the clinic's country; the agent's dialect
    # follows it (countries.py). Default Saudi Arabia.
    ("clinics", "country", "VARCHAR(7) DEFAULT 'sa'"),
    # 010_whatsapp_worker: the delivery worker's retry bookkeeping on
    # messages, and the §24 quarantine text on webhook_events (the
    # column mark_webhook_event_failed writes; it was missing, so a
    # failed webhook event crashed its own quarantine path).
    ("messages", "send_attempts", "INTEGER DEFAULT 0"),
    ("messages", "next_attempt_at", "TIMESTAMPTZ"),
    ("webhook_events", "last_error", "TEXT"),
    # 012_webhook_event_columns: the S10 replay-guard columns the webhook
    # ingress inserts (see routers/webhooks.py _ingest_one). Same class of
    # gap as last_error above: the insert named them but neither the model
    # nor migration 001 had them, so every real signed delivery died with
    # CompileError "Unconsumed column names: external_event_id,
    # signature_valid" (found live 2026-12-05).
    ("webhook_events", "external_event_id", "TEXT"),
    ("webhook_events", "signature_valid", "BOOLEAN DEFAULT TRUE"),
    # 011_sync_delta: delta-sync watermarks + outbox-replay keys.
    # ``updated_at`` on jobs / messages / staff memberships: those rows
    # change in place (job status, message delivery status, staff
    # role), so a ``since`` filter needs a moving watermark there.
    # The idempotency keys are the desktop outbox replay keys (same
    # pattern as the booking key above). Existing rows get NULL for
    # these columns until their first update — the delta endpoint
    # treats a missing ``since`` as a full pull, so nothing is lost.
    ("clinic_agent_jobs", "updated_at", "TIMESTAMPTZ"),
    ("messages", "updated_at", "TIMESTAMPTZ"),
    ("messages", "idempotency_key", "VARCHAR(128)"),
    ("tenant_users", "updated_at", "TIMESTAMPTZ"),
    ("patients", "idempotency_key", "VARCHAR(128)"),
    ("clinic_services", "idempotency_key", "VARCHAR(128)"),
    ("doctors", "idempotency_key", "VARCHAR(128)"),
    ("appointments", "patch_idempotency_key", "VARCHAR(128)"),
    ("waitlist_entries", "idempotency_key", "VARCHAR(128)"),
    # 016_latency_instrumentation: per-stage latency + reasoning on
    # agent_traces (see migrations/016_latency_instrumentation.sql).
    # Same class of gap as the columns above: create_all never adds a
    # column to an existing table, so a dev DB created before this
    # change would otherwise fail every trace insert with "no column
    # named latency_breakdown".
    ("agent_traces", "latency_breakdown", "JSON NOT NULL DEFAULT '{}'"),
    ("agent_traces", "total_latency_ms", "INTEGER"),
    ("agent_traces", "budget_status", "VARCHAR(16) NOT NULL DEFAULT 'unknown'"),
    ("agent_traces", "reasoning", "TEXT"),
    # The sync_deletions table itself is created by create_all in
    # init_db() (see clinic/models.py SyncDeletion); the migration
    # 011_sync_delta.sql is the source of truth for Supabase.
)


def _ensure_dashboard_columns(sync_conn) -> None:
    """Add any 002_dashboard_api column missing from an existing database."""
    import sqlalchemy as _sa

    inspector = _sa.inspect(sync_conn)
    for table, column, ddl in _DASHBOARD_COLUMNS:
        try:
            existing = {c["name"] for c in inspector.get_columns(table)}
        except Exception:
            continue  # table itself missing — create_all above owns that
        if column not in existing:
            sync_conn.execute(
                _sa.text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            )


# Unique indexes added after a table was created (see _DASHBOARD_COLUMNS).
# ``create_all`` never adds an index to an existing table either, so a
# database created before the index existed keeps accepting duplicates —
# and an INSERT ... ON CONFLICT naming it fails outright on SQLite
# ("ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE
# constraint"). Same DDL as the migration; IF NOT EXISTS keeps it safe
# to run on every boot.
_DASHBOARD_INDEXES: tuple[tuple[str, str, str], ...] = (
    # 012_webhook_event_columns: the S10 replay guard. A dev DB created
    # before main 759eff08 has the two columns (backfilled above) but no
    # index, so every signed webhook delivery died in the tests with the
    # ON CONFLICT error above instead of storing the event.
    (
        "webhook_events",
        "uq_webhook_events_provider_external",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_webhook_events_provider_external "
        "ON webhook_events (provider, external_event_id)",
    ),
)


def _ensure_dashboard_indexes(sync_conn) -> None:
    """Create any dashboard unique index missing from an existing database."""
    import sqlalchemy as _sa

    inspector = _sa.inspect(sync_conn)
    for table, name, ddl in _DASHBOARD_INDEXES:
        try:
            existing = {i["name"] for i in inspector.get_indexes(table)}
        except Exception:
            continue  # table itself missing — create_all above owns that
        if name not in existing:
            sync_conn.execute(_sa.text(ddl))
