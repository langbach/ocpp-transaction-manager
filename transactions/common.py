"""Station-local ownership and clock rules. No network, storage or HA objects."""

from collections.abc import Mapping
from typing import TypeVar

DEFAULT_MEASURAND = "Energy.Active.Import.Register"
Port = TypeVar("Port")
Id = int | str


def owners(
    tx: Id, active: Mapping[Port, Id], restored: Mapping[Port, Id], *, prefer_live=False
) -> set[Port]:
    """Collect all matching ports. Older HA branches prefer their live map."""
    if not tx:
        return set()
    live = {port for port, value in active.items() if value == tx}
    if prefer_live and live:
        return live
    return live | {port for port, value in restored.items() if value == tx}


def stored_time(value: object) -> float | None:
    """Reject invalid or out-of-range stored epoch seconds."""
    if type(value) not in (int, float) or not 0 < value < 253402300800:
        return None
    return float(value)


def elapsed_minutes(start: float, now: float) -> int:
    """Match the HA minute sensor and tolerate a wall clock adjustment."""
    return max(0, round((now - start) / 60))
