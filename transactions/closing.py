"""Select energy from one observation without mixing locations or units."""

from decimal import Decimal

from .common import DEFAULT_MEASURAND
from .periodic import Periodic
from .timing import _stop_time


def energy_value(sample):
    """Decode a raw import reading in kWh independently of phase and context."""
    if sample.get("format", "Raw") != "Raw":
        return None
    return Periodic._periodic_total({**sample, "phase": None, "context": "Sample.Periodic"})


def peer_phase(sample):
    """A reported second line phase rules out an isolated L1, whatever its value."""
    return sample.get("measurand", DEFAULT_MEASURAND) == DEFAULT_MEASURAND and sample.get(
        "phase"
    ) not in (None, "N", "L1", "L1-N")


def location_reading(samples, context, *, multiphase, location="Outlet"):
    """Prefer a whole register. An isolated L1 or L1-N can represent the outlet."""
    totals = []
    phases: dict[str, Decimal] = {}
    for sample in samples:
        if (
            sample.get("measurand", DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get("location", "Outlet") != location
            or sample.get("context") != context
        ):
            continue
        value = energy_value(sample)
        if value is None:
            continue
        phase = sample.get("phase")
        if phase is None:
            totals.append(value)
        elif phase in ("L1", "L2", "L3", "L1-N", "L2-N", "L3-N"):
            phases[phase] = max(phases.get(phase, value), value)
    total = max(totals, default=None)
    if total is None and not multiphase and len(phases) == 1:
        total = phases.get("L1", phases.get("L1-N"))
    return total, tuple(sorted(phases.items()))


def final_reading(closing, stamp, *, multiphase):
    """Combine split groups at the exact stop instant before classifying L1."""
    samples = []
    for group in closing:
        instant = _stop_time(group.get("timestamp"))
        if instant is None or instant > stamp:
            continue
        for sample in group.get("sampled_value", ()):
            if sample.get("location", "Outlet") != "Outlet":
                continue
            if peer_phase(sample):
                multiphase = True
            if instant == stamp:
                samples.append(sample)
    return location_reading(samples, "Transaction.End", multiphase=multiphase)
