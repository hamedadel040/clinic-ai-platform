"""Country → dialect mapping for the clinic agent.

The dialect FOLLOWS the country: there is no standalone dialect picker.
When the clinic picks its country, the agent's dialect (and reply
language) follow automatically:

* Saudi Arabia → Saudi dialect, Arabic
* UAE → Emirati dialect, Arabic
* Qatar / Kuwait → Gulf dialect, Arabic
* US / UK / Germany / France → English (dialect stays the generic Gulf
  value; it is unused when the reply language is English)

Only hard-currency target markets are listed. Egypt is deliberately
NOT here — no Egypt country option, no Egyptian dialect option. The
legacy ``"egyptian"`` dialect value still exists in the prompt code
(and in one old test) but is never offered anywhere in the UI and no
code path can set it anymore.
"""

from __future__ import annotations

#: Target markets only — hard-currency countries. No Egypt.
COUNTRY_OPTIONS: tuple[dict, ...] = (
    {"code": "sa", "dialect": "saudi", "timezone": "Asia/Riyadh", "currency": "SAR", "response_language": "ar"},
    {"code": "ae", "dialect": "emirati", "timezone": "Asia/Dubai", "currency": "AED", "response_language": "ar"},
    {"code": "qa", "dialect": "gulf", "timezone": "Asia/Qatar", "currency": "QAR", "response_language": "ar"},
    {"code": "kw", "dialect": "gulf", "timezone": "Asia/Kuwait", "currency": "KWD", "response_language": "ar"},
    {"code": "us", "dialect": "gulf", "timezone": "America/New_York", "currency": "USD", "response_language": "en"},
    {"code": "gb", "dialect": "gulf", "timezone": "Europe/London", "currency": "GBP", "response_language": "en"},
    {"code": "de", "dialect": "gulf", "timezone": "Europe/Berlin", "currency": "EUR", "response_language": "en"},
    {"code": "fr", "dialect": "gulf", "timezone": "Europe/Paris", "currency": "EUR", "response_language": "en"},
)

COUNTRY_CODES: frozenset[str] = frozenset(o["code"] for o in COUNTRY_OPTIONS)

#: Default country / dialect for a new clinic.
DEFAULT_COUNTRY = "sa"


def country_option(code: str | None) -> dict | None:
    """The option row for a country code, or None when unknown."""
    for option in COUNTRY_OPTIONS:
        if option["code"] == code:
            return option
    return None


def dialect_for_country(code: str | None) -> str:
    """The agent dialect a country implies ("saudi" / "emirati" / "gulf")."""
    option = country_option(code)
    return option["dialect"] if option else "gulf"


def apply_country(clinic, code: str) -> None:
    """Set a clinic's country and derive dialect + reply language from it.

    The caller must have validated ``code`` against ``COUNTRY_CODES``.
    Timezone / currency are NOT set here — the dashboard auto-fills
    them from the same option row when the country changes and sends
    them in the same save.
    """
    option = country_option(code)
    assert option is not None, f"unknown country code: {code!r}"
    clinic.country = option["code"]
    clinic.dialect = option["dialect"]
    clinic.response_language = option["response_language"]
