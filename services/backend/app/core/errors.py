"""Domain errors — local shim of the platform's ``app.core.errors``.

Same names, same inheritance shape (``DomainError`` is the base every
other error derives from), so the copied inbox code's ``except`` clauses
and FastAPI handlers behave as written. HTTP mapping lives in
``app/main.py``.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base domain error. ``code``/``details`` ride the API error body."""

    code = "domain_error"
    default_message = "domain error"

    def __init__(self, message: str | None = None, *, details: dict | None = None):
        super().__init__(message or self.default_message)
        self.message = message or self.default_message
        self.details = details or {}


class NotFoundError(DomainError):
    code = "not_found"
    default_message = "not found"


class ValidationError(DomainError):
    code = "validation_error"
    default_message = "validation error"


class PermissionDeniedError(DomainError):
    code = "permission_denied"
    default_message = "permission denied"


class ConflictError(DomainError):
    code = "conflict"
    default_message = "conflict"


class ExternalProviderError(DomainError):
    code = "external_provider_error"
    default_message = "external provider error"


class StorageUnavailableError(DomainError):
    code = "storage_unavailable"
    default_message = "storage unavailable"


class InvalidCursorError(DomainError):
    code = "invalid_cursor"
    default_message = "invalid cursor"
