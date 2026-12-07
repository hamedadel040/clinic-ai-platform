"""Fact ledger — the numbers a reply may honestly use (grounding §12).

Ported from the store customer agent's ``ledger.py`` (same logic,
re-skinned comments). Facts come ONLY from tool results the run
actually executed. Anything else the model writes is unsourced and the
grounding controller will bounce it.

ISO dates are EXCLUDED on purpose: a raw ``2026-12-25`` would leave the
model's "25 ديسمبر" ungrounded. Tools that carry dates (slot labels,
appointment confirmations) return a ready-phrased label with Western
digits instead — see ``_slot_label`` in ``tools/appointments.py``.
"""

from __future__ import annotations

from decimal import Decimal

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_uuid_string(s: str) -> bool:
    """True when ``s`` is a UUID: 8-4-4-4-12 hex groups, nothing else."""
    parts = s.split("-")
    if [len(part) for part in parts] != [8, 4, 4, 4, 12]:
        return False
    return all(ch in _HEX_DIGITS for part in parts for ch in part)


def _is_iso_date_prefix(s: str) -> bool:
    """True when ``s`` starts with a YYYY-MM-DD date (prefix, not full).

    Mirrors the old ``^\\d{4}-\\d{2}-\\d{2}`` match: a timestamp such
    as ``2026-12-07T09:00:00+03:00`` still counts as starting with a
    date, and the date itself is never validated here — callers that
    need a real date parse it themselves.
    """
    if len(s) < 10:
        return False
    return (
        s[0:4].isdigit()
        and s[4] == "-"
        and s[5:7].isdigit()
        and s[7] == "-"
        and s[8:10].isdigit()
    )

_IGNORE_KEY_SUFFIXES = ("_id", "_at", "_url", "_token", "_hash")
_IGNORE_KEYS = frozenset(
    {
        "id",
        "uuid",
        "code",
        "barcode",
        "tracking_number",
        "phone",
        "email",
        "url",
        "image",
        "media_url",
        "image_url",
        # Instructions TO the model, not facts ABOUT the business. A guidance
        # sentence is not quotable data: counted as a fact it would also turn an
        # empty result ("nothing to ground on") into one that grounds strictly.
        "note",
        "hint",
    }
)


# Keys whose ISO values are metadata timestamps, not appointment/slot
# dates. A knowledge item's ``updated_at`` is when the row was last
# edited; treating it as a "tool date" made the weekday gate compare the
# reply's weekday against the wrong day (live bug 2026-12-06, trace
# d083f1f9: a Saturday updated_at withheld a Monday appointment's
# cancel reply). Real date fields (starts_at, ends_at, new_starts_at,
# date) are NOT in this set and keep counting as tool dates.
_METADATA_DATE_KEYS = frozenset(
    {
        "updated_at",
        "created_at",
        "deleted_at",
        "verified_at",
        "published_at",
        "archived_at",
        "resolved_at",
        "closed_at",
        "accepted_at",
        "effective_from",
        "effective_to",
    }
)


def _should_ignore_key(key: str) -> bool:
    k = key.lower()
    if k in _IGNORE_KEYS:
        return True
    return any(k.endswith(suffix) for suffix in _IGNORE_KEY_SUFFIXES)


def _is_id_or_date_string(s: str) -> bool:
    s_clean = s.strip()
    if _is_uuid_string(s_clean):
        return True
    if _is_iso_date_prefix(s_clean):
        return True
    return False


def _walk_scalars(value, out: list[str]) -> None:
    """Collect non-bool scalar leaves representing actual business facts.
    Excludes UUIDs, ISO dates, URLs, and entity ID columns."""
    if isinstance(value, dict):
        for key, child in value.items():
            if _should_ignore_key(str(key)):
                continue
            _walk_scalars(child, out)
    elif isinstance(value, list):
        for child in value:
            _walk_scalars(child, out)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, (int, float, Decimal)):
        out.append(str(value))
    elif isinstance(value, str):
        if not _is_id_or_date_string(value):
            out.append(value)


def facts_from_tool_calls(
    tool_calls_made: list[dict],
    *,
    policy_facts: list[str] | None = None,
) -> list[str]:
    """String facts from every OK tool result of this run.

    Failed or denied tool calls contribute nothing — their error text must
    never become quotable "data". Money stays the exact Decimal string the
    tools serialized, which is what makes substring matching reliable
    for prices.

    Policy numbers are NOT pre-approved: a policy number is a fact only when
    a tool actually returned it (clinic info over the tenant's own policy)
    or a caller passes that tenant's verified policy numbers in explicitly.
    """
    facts: list[str] = []
    if policy_facts:
        facts.extend(policy_facts)

    for call in tool_calls_made:
        if call.get("status") != "ok":
            continue
        result = call.get("result")
        if isinstance(result, dict):
            _walk_scalars(result, facts)
    return facts


def grouped_facts_from_tool_calls(tool_calls_made: list[dict]) -> list[dict]:
    """Per-tool-call fact groups (P1-3/P1-7 bound grounding).

    Each ``ok`` call yields ``{"tool", "facts", "service_names",
    "doctor_names", "dates"}`` — the names/dates are pulled from the
    result's own fields so a price can be bound to the service it came
    from instead of to any numeral in a flat bag of facts.
    """
    groups: list[dict] = []
    for call in tool_calls_made or []:
        if call.get("status") != "ok":
            continue
        result = call.get("result")
        if not isinstance(result, dict):
            continue
        facts: list[str] = []
        _walk_scalars(result, facts)
        names_s: set[str] = set()
        names_d: set[str] = set()
        dates: set[str] = set()
        def _walk(v):
            if isinstance(v, dict):
                for k, child in v.items():
                    lk = str(k).lower()
                    if lk in ("service_name", "name") and isinstance(child, str) and child.strip():
                        names_s.add(child.strip())
                    if lk == "doctor_name" and isinstance(child, str) and child.strip():
                        names_d.add(child.strip())
                    # Dates are appointment/slot dates only. A metadata
                    # timestamp (updated_at, created_at, ...) is not a
                    # date the reply can be about — see _METADATA_DATE_KEYS.
                    if (
                        isinstance(child, str)
                        and _is_iso_date_prefix(child.strip())
                        and lk not in _METADATA_DATE_KEYS
                    ):
                        dates.add(child.strip()[:10])
                    # Only recurse into containers. A string child was
                    # already handled above; recursing into it would hit
                    # the bare-string branch below and re-add it to
                    # dates without the metadata-key check.
                    if isinstance(child, (dict, list)):
                        _walk(child)
            elif isinstance(v, list):
                for c in v:
                    _walk(c)
            elif isinstance(v, str) and _is_iso_date_prefix(v.strip()):
                dates.add(v.strip()[:10])
        _walk(result)
        groups.append({
            "tool": call.get("name"),
            "facts": facts,
            "service_names": sorted(names_s),
            "doctor_names": sorted(names_d),
            "dates": sorted(dates),
        })
    return groups
