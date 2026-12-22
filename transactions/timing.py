"""Shared 1.6 time comparison, including digits beyond microseconds."""

import re
from datetime import datetime

_StopTime = tuple[datetime, str]


def _stop_time(value) -> _StopTime | None:
    """Compare aware RFC 3339 times without changing the replay key."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.([0-9]+))?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    )
    if not match:
        return None
    try:
        stamp = datetime.fromisoformat(value.upper())
    except ValueError:
        return None
    # datetime truncates after six digits. Compare the remaining decimal
    # digits exactly, ignoring trailing zeroes. Bound retained input.
    extra = (match[1] or "")[6:].rstrip("0")
    return (stamp, extra) if len(extra) <= 64 else None
