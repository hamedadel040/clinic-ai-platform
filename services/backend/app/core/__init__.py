"""Local ``app.core`` shims.

The copied inbox module (``app/modules/conversations``) was written against
the platform's ``app.core`` package, which is NOT part of this assembly.
Every module in this package is a thin local replacement that provides the
exact names the copied code imports — nothing more. See ``README.md`` for
the per-shim status (real, minimal, or stub) and what production must
replace.
"""
