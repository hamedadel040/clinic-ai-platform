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


def get_engine():
    """Lazily create the async engine from settings (or the local SQLite file)."""
    global _engine
    if _engine is None:
        url = get_settings().database_url or _default_database_url()
        # Postgres (e.g. Supabase) requires TLS. asyncpg takes an SSLContext
        # via connect_args; keep the DATABASE_URL itself scheme-only
        # (postgresql+asyncpg://...) so no duplicate ssl kwarg is passed.
        if url.startswith("sqlite"):
            connect_args = {"check_same_thread": False}
        elif url.startswith("postgresql"):
            import ssl

            # Supabase Postgres presents a certificate chain the container's
            # CA bundle cannot verify (self-signed cert in chain). Traffic
            # stays TLS-encrypted; only chain verification is skipped.
            # Keep the DATABASE_URL itself scheme-only
            # (postgresql+asyncpg://...) so no duplicate ssl kwarg is passed.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            connect_args = {"ssl": ctx}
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
    # 007_whatsapp_worker: retry bookkeeping for the outbound drain
    # (next_attempt_at also doubles as the claim stamp while a row is
    # 'sending'); the webhook quarantine text.
    ("messages", "send_attempts", "INTEGER DEFAULT 0"),
    ("messages", "next_attempt_at", "TIMESTAMPTZ"),
    ("webhook_events", "last_error", "TEXT"),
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
