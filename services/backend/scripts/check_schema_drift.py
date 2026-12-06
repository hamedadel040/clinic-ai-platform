"""Schema-drift guard — fail CI when the models and the migrations disagree.

Why this exists (2026-12-06): the P1+P2 commit added five columns to the
SQLAlchemy models with no migration file. The live Supabase tables never
got them, so every ``SELECT`` of a Clinic row failed and
``POST /api/jobs/run`` 500'd for ~12 hours. The test suite never caught
it: the test DB is built with ``create_all`` from the models, so the
columns always exist there.

What this does: applies every ``migrations/*.sql`` file, in filename
order, to an EMPTY Postgres database, reflects the resulting schema, and
compares it with the models' schema (``Base.metadata``) — table by table,
column by column. Any difference exits non-zero so the merge is blocked
before it reaches live.

What it compares (and what it deliberately does NOT):

* Tables: present in models but missing from the migrations, or vice
  versa — both are drift.
* Columns: present on one side but missing on the other — both are drift.
  A column the models have but the migrations lack is exactly the
  2026-12-06 bug class (a SELECT names it, Postgres 500s).
* Types: compared by family, not by spelling. SQLAlchemy's generic types
  and the PostgreSQL-reflected types spell the same thing differently
  (``String`` vs ``VARCHAR``, ``Float`` vs ``DOUBLE PRECISION``), so the
  comparison normalises those. A length is only compared when BOTH sides
  specify one. ``JSON`` and ``JSONB`` are treated as the same family:
  the live schema already uses ``JSONB`` where the model says ``JSON``
  (``handovers.packet``), and the two spellings are interchangeable for
  every query this codebase runs — neither can break a SELECT.
* Nullability is NOT compared. The live schema and the models disagree
  on nullability in a few pre-existing spots, and a nullability
  difference cannot 500 a SELECT. Enforcing it would make the guard fail
  on the current tree for something harmless.

What it does NOT do:

* It never calls ``init_db()`` / ``create_all`` — that would create the
  missing columns and mask the very drift this guard exists to catch.
* It never touches the live database. It aborts unless the target
  database is empty (``--skip-apply`` is the exception: compare the
  models against an existing database without applying anything, for
  local verification or a staging check).
* ``migrations/seed_dev_live.sql`` is seed data, not schema — skipped.
  ``migrations/versions/`` holds an alembic migration for reference
  only — ignored.

Usage (CI runs this against the ``postgres`` service container)::

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres \\
        python scripts/check_schema_drift.py

Exit codes: 0 = no drift, 1 = drift found, 2 = usage / environment error.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# The script lives in services/backend/scripts/; the backend root (the
# directory that holds the ``app`` package) is its parent's parent.
BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

import asyncpg  # noqa: E402
from sqlalchemy import MetaData  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

MIGRATIONS_DIR = BACKEND_ROOT / "migrations"

# Seed data, not schema — never applied by this check.
SKIP_FILES = {"seed_dev_live.sql"}


def _migration_files() -> list[Path]:
    """All schema migration files, in the order they must be applied."""
    files = sorted(
        p
        for p in MIGRATIONS_DIR.glob("*.sql")
        if p.name not in SKIP_FILES
    )
    if not files:
        raise SystemExit(f"no migration files found in {MIGRATIONS_DIR}")
    return files


async def _assert_empty(conn: asyncpg.Connection) -> None:
    """Refuse to apply migrations to a database that already has tables."""
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'public'"
    )
    if count:
        raise SystemExit(
            "ERROR: target database is not empty "
            f"({count} table(s) in schema public). Refusing to apply "
            "migrations here — point DATABASE_URL at an empty database "
            "or re-run with --skip-apply to compare only."
        )


async def apply_migrations(dsn: str) -> list[str]:
    """Apply every migration file to the (empty) database, in order."""
    files = _migration_files()
    conn = await asyncpg.connect(dsn)
    try:
        await _assert_empty(conn)
        for path in files:
            sql = path.read_text(encoding="utf-8")
            # Whole-file execute: some migrations contain $$-quoted
            # function bodies, so the file must not be split on ';'.
            await conn.execute(sql)
            print(f"applied {path.name}")
    finally:
        await conn.close()
    return [p.name for p in files]


def load_model_metadata() -> MetaData:
    """Import the app so every model module registers on Base.metadata.

    Importing ``app.main`` pulls in the explicit model-module list the
    app itself maintains for ``create_all`` — do not hand-maintain a
    second list here, or the guard would silently miss tables. This
    import must never run ``init_db()`` (see the module docstring).
    """
    import app.main  # noqa: F401
    from app.core.db import Base

    return Base.metadata


async def reflect_migrated_schema(dsn: str) -> MetaData:
    """Reflect the schema of the migration-applied database.

    SQLAlchemy's default async Postgres driver is psycopg, which is not
    a backend dependency (the backend uses asyncpg) — a bare
    ``postgresql://`` DSN fails in CI with ``No module named 'psycopg'``.
    Normalize the scheme to ``postgresql+asyncpg://`` so reflection uses
    the driver that is actually installed.
    """
    from urllib.parse import urlparse, urlunparse

    parsed = urlparse(dsn)
    if parsed.scheme in ("postgres", "postgresql"):
        dsn = urlunparse(parsed._replace(scheme="postgresql+asyncpg"))
    engine = create_async_engine(dsn)
    try:
        metadata = MetaData()
        async with engine.begin() as conn:
            await conn.run_sync(metadata.reflect)
        return metadata
    finally:
        await engine.dispose()


def _type_signature(col_type) -> str:
    """Normalized type signature for comparison (family, not spelling).

    See the module docstring for why ``String``/``VARCHAR``,
    ``Float``/``DOUBLE PRECISION`` and ``JSON``/``JSONB`` compare equal.
    """
    name = type(col_type).__name__.lower()
    if name in ("varchar", "string"):
        length = getattr(col_type, "length", None)
        return f"varchar({length})" if length else "varchar"
    if name in ("char", "bpchar"):
        length = getattr(col_type, "length", None)
        return f"char({length})" if length else "char"
    if name == "numeric":
        precision = getattr(col_type, "precision", None)
        if precision is not None:
            return f"numeric({precision},{getattr(col_type, 'scale', 0) or 0})"
        return "numeric"
    if name in ("timestamp", "datetime"):
        return "timestamptz" if getattr(col_type, "timezone", False) else "timestamp"
    if name == "array":
        return f"array<{_type_signature(col_type.item_type)}>"
    if name == "enum":
        return "enum(" + ",".join(sorted(col_type.labels or [])) + ")"
    if name in ("float", "double_precision", "double"):
        return "float"
    if name in ("json", "jsonb"):
        # Interchangeable for every query this codebase runs; the live
        # schema already mixes them (handovers.packet is JSONB in the
        # migrations, JSON in the model).
        return "json"
    if name in ("uuid",):
        return "uuid"
    if name == "boolean":
        return "boolean"
    if name == "integer":
        return "integer"
    if name == "bigint":
        return "bigint"
    if name == "smallint":
        return "smallint"
    if name == "text":
        return "text"
    if name == "date":
        return "date"
    if name == "interval":
        return "interval"
    if name in ("large_binary", "bytea"):
        return "bytea"
    return name


def _type_compatible(model_type: str, migrated_type: str) -> bool:
    """True when two normalized signatures describe the same column type.

    A length is only enforced when BOTH sides specify one: a model
    ``String`` (unbounded) against a migration ``VARCHAR(255)`` is
    compatible — the database accepts everything the model can send.
    """
    if model_type == migrated_type:
        return True
    model_base = model_type.split("(", 1)[0]
    migrated_base = migrated_type.split("(", 1)[0]
    if model_base != migrated_base:
        return False
    # Same family, different length detail, and at least one side left
    # the length unspecified — compatible.
    return "(" not in model_type or "(" not in migrated_type


def compare(model: MetaData, migrated: MetaData) -> list[str]:
    """Return one human-readable line per schema difference found."""
    diffs: list[str] = []
    model_tables = set(model.tables)
    migrated_tables = set(migrated.tables)
    for table in sorted(model_tables - migrated_tables):
        diffs.append(f"TABLE MISSING IN MIGRATIONS: {table}")
    for table in sorted(migrated_tables - model_tables):
        diffs.append(f"TABLE MISSING IN MODELS: {table}")
    for table in sorted(model_tables & migrated_tables):
        model_cols = model.tables[table].columns
        migrated_cols = migrated.tables[table].columns
        model_names = set(model_cols.keys())
        migrated_names = set(migrated_cols.keys())
        for col in sorted(model_names - migrated_names):
            diffs.append(f"COLUMN MISSING IN MIGRATIONS: {table}.{col}")
        for col in sorted(migrated_names - model_names):
            diffs.append(f"COLUMN MISSING IN MODELS: {table}.{col}")
        for col in sorted(model_names & migrated_names):
            model_sig = _type_signature(model_cols[col].type)
            migrated_sig = _type_signature(migrated_cols[col].type)
            if not _type_compatible(model_sig, migrated_sig):
                diffs.append(
                    f"TYPE MISMATCH: {table}.{col}: "
                    f"models={model_sig} migrations={migrated_sig}"
                )
    return diffs


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fail when the SQLAlchemy models and the SQL "
        "migrations disagree about the schema."
    )
    parser.add_argument(
        "--skip-apply",
        action="store_true",
        help="compare the models against the existing database without "
        "applying migrations (verification / staging use only)",
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="Postgres DSN (default: $DATABASE_URL)",
    )
    args = parser.parse_args()

    import os

    dsn = args.dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        print(
            "ERROR: no database given — set DATABASE_URL or pass --dsn "
            "(postgresql://user:password@host:port/db).",
            file=sys.stderr,
        )
        return 2

    if args.skip_apply:
        print("comparing models against the existing database (--skip-apply)")
    else:
        applied = await apply_migrations(dsn)
        print(f"applied {len(applied)} migration file(s)")

    models = load_model_metadata()
    migrated = await reflect_migrated_schema(dsn)
    print(
        f"tables: models={len(models.tables)} "
        f"migrations={len(migrated.tables)}"
    )

    diffs = compare(models, migrated)
    if not diffs:
        print("OK: no schema drift — models and migrations agree.")
        return 0
    print(f"SCHEMA DRIFT ({len(diffs)} difference(s)):")
    for diff in diffs:
        print(f" - {diff}")
    print(
        "Fix: add (or correct) a migration file for the difference above, "
        "in the same branch as the model change."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
