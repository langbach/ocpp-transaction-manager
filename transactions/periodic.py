"""OCPP 1.6 meter decisions extracted from lbbrhzn/ocpp (MIT)."""

import math
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

from .common import DEFAULT_MEASURAND
from .timing import _stop_time


class _Register(NamedTuple):
    """Keep the original reading at the time boundary through clock rollback."""

    stamp: tuple[datetime, str] | None
    original: Decimal
    highest: Decimal
    location: str
    evidence_stamp: tuple[datetime, str] | None = None
    rejected: tuple[tuple[datetime, str], ...] = ()
    single_phase: bool = False
    rejected_until: tuple[datetime, str] | None = None


class Periodic:
    """Stateless rules for the OCPP 1.6 adapter."""

    # The HA adapter accepts corrections at equal timestamps (#2325).
    accept_same_time_corrections = True

    @staticmethod
    def _periodic_total(sample):
        """Read an unphased periodic import register in kWh, including defaults."""
        if (
            sample.get("measurand", DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get("phase") is not None
            or sample.get("context", "Sample.Periodic") != "Sample.Periodic"
            or sample.get("unit", "Wh") not in ("Wh", "kWh")
        ):
            return None
        try:
            raw = str(sample.get("value"))
            if "_" in raw:
                return None
            value = Decimal(raw)
        except InvalidOperation:
            return None
        if not value.is_finite() or not math.isfinite(float(value)) or value < 0:
            return None
        if sample.get("unit") == "kWh":
            return value
        # Shift the decimal point without rounding a long Wh reading.
        sign, digits, exponent = value.as_tuple()
        return Decimal((sign, digits, int(exponent) - 3))

    _register_time = staticmethod(_stop_time)

    def _partition(self, samples, latest):
        """Parse totals once and keep phase fragments out of the total selector."""
        valid, totals, phase_indices = [], [], set()
        for sample in samples:
            if (
                sample.get("measurand", DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and sample.get("context", "Sample.Periodic") == "Sample.Periodic"
            ):
                if sample.get("phase") is not None:
                    phase_indices.add(len(valid))
                else:
                    value = self._periodic_total(sample)
                    # The manager has already validated each raw measurement.
                    totals.append((sample.get("location", "Outlet"), value))
            valid.append(sample)
        if not phase_indices or not (totals or latest):
            return valid, totals, []
        phases, remaining = [], []
        for i, sample in enumerate(valid):
            (phases if i in phase_indices else remaining).append(sample)
        return remaining, totals, phases

    def _promote_phase(self, samples, totals, phase_samples, latest, fresh, multiphase):
        # A single-phase charger can switch from an unphased register to
        # L1 or L1-N (#2213). A lower phase reading is not itself a total.
        promoted = False
        if (
            not totals
            and len(phase_samples) == 1
            and (fresh or latest.single_phase)
            and isinstance(latest.location, str)
            and latest.location not in multiphase
        ):
            phase = phase_samples[0]
            candidate = {**phase, "phase": None}
            value = self._periodic_total(candidate)
            if (
                phase["phase"] in ("L1", "L1-N")
                and phase.get("format", "Raw") == "Raw"
                and phase.get("location", "Outlet") == latest.location
                and value is not None
                and (value > latest.highest or (latest.single_phase and value == latest.highest))
            ):
                promoted = True
                samples.append(candidate)
                totals.append((latest.location, value))
        return promoted

    def _ordered_registers(self, samples, timestamp, latest, multiphase):
        """Select comparable registers independently of whether time is known."""
        stamp = self._register_time(timestamp)
        previous = latest.stamp if latest else None
        # Telemetry at the same instant as a repeated register is not new
        # activity, even when sent in a separate group or message.
        fresh = previous is None or stamp is None or stamp > previous
        samples, totals, phase_samples = self._partition(samples, latest)
        promoted = self._promote_phase(samples, totals, phase_samples, latest, fresh, multiphase)
        # Keep the Inlet activity boundary independent of the selected meter.
        # Rejected Outlet timestamps must not suppress later live telemetry.
        evidence_stamp = latest.evidence_stamp if latest else None
        new_time = stamp is not None and (evidence_stamp is None or stamp > evidence_stamp)
        selected, current, activity = self._select_register(
            samples,
            totals,
            stamp,
            latest,
            fresh
            and (stamp is None or new_time)
            and not (latest and stamp in latest.rejected)
            and not (latest and latest.rejected_until and stamp and stamp <= latest.rejected_until),
        )
        if (
            current
            and latest
            and current.location == latest.location
            and (latest.single_phase or (promoted and activity))
        ):
            current = current._replace(single_phase=True)
        if new_time and any(place == "Inlet" for place, _ in totals):
            current = current._replace(evidence_stamp=stamp)
        return selected, current, activity

    def _select_register(self, samples, totals, stamp, latest, fresh):
        """Keep energy selection independent of evidence for a running session."""
        previous = latest.stamp if latest else None
        if not totals:
            # An isolated L1 or clock sample can otherwise become the session
            # total when sent separately from a discarded periodic register.
            if not fresh:
                return self._without_registers(samples), latest, False
            # After a clock rollback the old timeline can overtake our last
            # timestamp. Wait for a comparable total before trusting telemetry.
            recovering = latest and latest.highest > latest.original
            return samples, latest, bool(samples) and not recovering
        location = latest.location if latest else totals[0][0]
        if any(place == "Outlet" for place, _ in totals):
            location = "Outlet"
        highest = max((v for place, v in totals if place == location), default=None)
        if highest is None:
            # New Inlet telemetry can prove that charging continues without
            # becoming an Outlet total. Replays are not new evidence.
            other = self._without_registers(samples)
            inlet = stamp is not None and any(p == "Inlet" for p, _ in totals)
            return other, latest, fresh and (inlet or bool(other))
        selected = self._without_registers(samples, location)
        if latest and latest.location == location:
            if stamp is None:
                if highest <= latest.highest:
                    return self._without_registers(samples), latest, False
                # Keep the last comparable timestamp and any increase in energy.
                return (
                    selected,
                    latest._replace(highest=highest),
                    True,
                )
            if highest <= latest.highest and (
                stamp in latest.rejected
                or (latest.rejected_until is not None and stamp <= latest.rejected_until)
            ):
                return self._without_registers(samples), latest, False
            # After an advance on an older or unknown clock, queued reports
            # can cross the old time boundary before the meter catches up.
            if latest.highest > latest.original and highest < latest.highest:
                # A split voltage report can arrive after the clock recovers.
                # Reject only the matching times, not every intervening sample.
                if fresh and stamp not in latest.rejected:
                    rejected = (*latest.rejected, stamp)
                    if len(rejected) > 32:
                        # Bound memory without accepting a replay of an evicted
                        # time. Require fresh telemetry beyond the oldest time.
                        oldest = min(rejected)
                        latest = latest._replace(
                            rejected_until=max(oldest, latest.rejected_until or oldest)
                        )
                        rejected = tuple(t for t in rejected if t != oldest)
                    latest = latest._replace(rejected=rejected)
                return self._without_registers(samples), latest, False
            if stamp == previous and (
                highest in (latest.original, latest.highest)
                or (not self.accept_same_time_corrections and highest < latest.highest)
            ):
                return self._without_registers(samples), latest, False
            if previous is not None and stamp < previous:
                # Compare decimal energy across units without a tolerance
                # that could turn a real increase into a duplicate.
                if highest <= latest.highest:
                    return self._without_registers(samples), latest, False
                return selected, latest._replace(highest=highest), True
        evidence_stamp = latest.evidence_stamp if latest else None
        rejected = ()
        rejected_until = None
        if latest and latest.location == location and stamp is not None:
            rejected = tuple(t for t in latest.rejected if t >= stamp)
            rejected_until = latest.rejected_until
        return (
            selected,
            _Register(
                stamp,
                highest,
                highest,
                location,
                evidence_stamp,
                rejected,
                rejected_until=rejected_until,
            ),
            True,
        )

    @staticmethod
    def _without_registers(samples, keep=None):
        """Keep unrelated telemetry without promoting a secondary energy sample."""
        return [
            sample
            for sample in samples
            if sample.get("measurand", DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get("context")
            in (
                "Transaction.Begin",
                "Transaction.End",
            )
            or (keep is not None and sample.get("location", "Outlet") == keep)
        ]
