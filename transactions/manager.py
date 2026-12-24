"""One synchronous transaction coordinator per station. The caller serializes events."""

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from .closing import energy_value, final_reading, location_reading, peer_phase
from .common import DEFAULT_MEASURAND, Id, elapsed_minutes, owners, stored_time
from .periodic import Periodic, _Register
from .timing import _stop_time, _StopTime


@dataclass(frozen=True)
class Outlet:
    """A positive connector, optionally qualified by EVSE for future adapters."""

    connector: int
    evse: int | None = None

    def __post_init__(self):
        if type(self.connector) is not int or self.connector <= 0:
            raise ValueError("Station telemetry does not identify a connector")
        if self.evse is not None and (type(self.evse) is not int or self.evse <= 0):
            raise ValueError("Invalid EVSE")


@dataclass(frozen=True)
class Session:
    """Host-provided session evidence. All energy fields use kWh."""

    outlet: Outlet
    tx: Id
    baseline: Decimal | None
    started: float | None = None
    estimated: bool = False
    direct: bool = False

    def __post_init__(self):
        if not isinstance(self.outlet, Outlet):
            raise ValueError("Missing outlet")
        if not (
            (type(self.tx) is int and self.tx > 0)
            or (type(self.tx) is str and 0 < len(self.tx) <= 36)
        ):
            raise ValueError("Invalid transaction identity")
        if self.baseline is not None and (
            not isinstance(self.baseline, Decimal)
            or not self.baseline.is_finite()
            or self.baseline < 0
        ):
            raise ValueError("Invalid meter start")
        if type(self.estimated) is not bool or type(self.direct) is not bool:
            raise ValueError("Invalid provenance")
        if self.started is not None and stored_time(self.started) is None:
            raise ValueError("Invalid start time")

    def minutes(self, now: float) -> int | None:
        return None if self.started is None else elapsed_minutes(self.started, now)

    def energy(self, total: Decimal) -> Decimal | None:
        if self.direct:
            return total
        if self.baseline is None or total < self.baseline:
            return None
        return total - self.baseline


class Outcome(StrEnum):
    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"
    STALE = "stale"
    DUPLICATE = "duplicate"
    CLOSED = "closed"


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    session: Session | None = None
    kwh: Decimal | None = None
    telemetry: tuple[dict, ...] = ()
    activity: bool = False
    register_kwh: Decimal | None = None
    phase_kwh: tuple[tuple[str, Decimal], ...] = ()
    # The stop is stamped before activity already seen in its session.
    time_anomaly: bool = False


Receipt = tuple[int, _StopTime, int]


class TransactionManager:
    """Manage exact ownership only. HA decides what to do with unresolved messages."""

    def __init__(self, outlets, *, accept_same_time_corrections: bool = False):
        self._ports = frozenset(outlets)
        if not self._ports or not all(isinstance(p, Outlet) for p in self._ports):
            raise ValueError("Configure the station's outlets")
        self._live: dict[Outlet, Session] = {}
        self._saved: dict[Outlet, Session] = {}
        self._registers: dict[Outlet, _Register] = {}
        self._multiphase: dict[Outlet, set[str]] = {}
        self._receipts: dict[Receipt, Outlet] = {}
        self._last: dict[Outlet, Receipt] = {}
        self._periodic = Periodic()
        self._periodic.accept_same_time_corrections = accept_same_time_corrections
        self._last_activity: dict[Outlet, _StopTime] = {}
        self._generation = 0
        self._started_in: dict[Outlet, int] = {}
        self._displaced: dict[Id, None] = {}
        # Present once a low reading suggested session energy. False after a
        # later reading fitted the register again.
        self._direct: dict[Outlet, bool] = {}
        self._inlet: set[Outlet] = set()
        self._outlet_time: dict[Outlet, _StopTime] = {}

    @property
    def generation(self):
        return self._generation

    def restore(self, session: Session):
        """Install a startup snapshot only before local activity at this outlet."""
        p = session.outlet
        if p not in self._ports or p in self._live or p in self._last or p in self._saved:
            raise ValueError("Unexpected or late snapshot")
        self._saved[p] = session

    def start(self, session: Session) -> Session | None:
        """Only an explicit start can replace a session. Return an unclosed one it displaces."""
        p = session.outlet
        if p not in self._ports:
            raise ValueError("Unknown outlet")
        if p in self._live and self._live[p].tx == session.tx:
            if self._live[p] != session:
                raise ValueError("Conflicting start")
            return None
        if (p in self._last and self._last[p][0] == session.tx) or any(
            key[0] == session.tx and port == p for key, port in self._receipts.items()
        ):
            raise ValueError("Transaction already closed")
        displaced = self._live.get(p) or self._saved.get(p)
        self._saved.pop(p, None)
        self._last_activity.pop(p, None)
        self._registers.pop(p, None)
        self._multiphase.pop(p, None)
        self._outlet_time.pop(p, None)
        self._inlet.discard(p)
        self._direct.pop(p, None)
        self._live[p] = session
        self._started_in[p] = self._generation
        # A start for a restored ID confirms that session.
        if displaced is None or displaced.tx == session.tx:
            return None
        self._displaced[displaced.tx] = None
        if len(self._displaced) > 128:
            del self._displaced[next(iter(self._displaced))]
        return displaced

    def resolve(self, tx: Id, outlet: Outlet | None = None) -> Decision:
        """A saved row is a candidate, never by itself proof of ongoing activity."""
        if type(tx) not in (int, str):
            return Decision(Outcome.UNKNOWN)
        candidates = owners(
            tx, {p: s.tx for p, s in self._live.items()}, {p: s.tx for p, s in self._saved.items()}
        )
        if outlet is not None:
            if outlet not in candidates:
                return Decision(Outcome.STALE if outlet in self._live else Outcome.UNKNOWN)
            candidates = {outlet}
        if len(candidates) != 1:
            return Decision(Outcome.AMBIGUOUS if candidates else Outcome.UNKNOWN)
        p = next(iter(candidates))
        return Decision(Outcome.MATCHED, self._live.get(p) or self._saved[p])

    def boot(self, *, requested: bool):
        """The host classifies the boot. A reconnect alone requires no call."""
        if not requested:
            self._generation += 1
            self._registers.clear()
            self._inlet.clear()
            self._outlet_time.clear()
            self._last_activity.clear()

    @staticmethod
    def _observations(samples):
        """Validate raw observations before choosing a location or aggregating."""
        valid, phases = [], []
        for sample in samples:
            if sample.get("format", "Raw") != "Raw":
                continue
            if sample.get("measurand", DEFAULT_MEASURAND) == DEFAULT_MEASURAND:
                if energy_value(sample) is None:
                    continue
                if sample.get("phase") is not None:
                    phases.append(sample)
            else:
                raw = str(sample.get("value"))
                if "_" in raw:
                    continue
                try:
                    value = Decimal(raw)
                except InvalidOperation:
                    continue
                if not value.is_finite():
                    continue
            valid.append(sample)
        return valid, phases

    def meter(self, outlet: Outlet, tx: Id, group: dict, *, generation: int) -> Decision:
        """Apply one decoded 1.6 periodic or clock bucket. Late work carries its original generation."""
        if generation != self.generation:
            return Decision(Outcome.STALE)
        if not isinstance(outlet, Outlet):
            raise ValueError("Missing outlet")
        match = self.resolve(tx, outlet)
        if match.session is None:
            return match
        samples = group["sampled_value"]
        if any(
            s.get("context", "Sample.Periodic") not in ("Sample.Periodic", "Sample.Clock")
            for s in samples
        ):
            raise ValueError("Supply only periodic or clock samples")
        # A reported peer phase rules out a single-phase total even if
        # its value cannot establish activity or be added to the register.
        multi = self._multiphase.get(outlet, set()).union(
            s.get("location", "Outlet") for s in samples if peer_phase(s)
        )
        samples, phases = self._observations(samples)
        # Clock samples are evidence, not periodic ordering watermarks.
        clock = None
        inlet_clock = None
        periodic = [s for s in samples if s.get("context") != "Sample.Clock"]
        previous = self._registers.get(outlet)
        selected, current, activity = self._periodic._ordered_registers(
            periodic, group.get("timestamp"), previous, multi
        )
        # A phase can prove activity even when the energy selector withholds it.
        activity = activity or bool(phases)
        # Energy and evidence of activity use independent clocks. A repeated
        # voltage report can refresh telemetry without proving a new event.
        stamp = _stop_time(group.get("timestamp"))
        prior = self._last_activity.get(outlet)
        fresh = stamp is not None and (prior is None or stamp > prior)
        if fresh:
            telemetry = [
                s
                for s in samples
                if s.get("context") == "Sample.Clock"
                and s.get("measurand", DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            ]
            selected.extend(telemetry)
            activity = activity or bool(telemetry)
        if fresh and not any(self._periodic._periodic_total(s) is not None for s in periodic):
            clock, _ = location_reading(samples, "Sample.Clock", multiphase="Outlet" in multi)
            inlet_clock, _ = location_reading(
                samples, "Sample.Clock", location="Inlet", multiphase="Inlet" in multi
            )
            selected.extend(
                s
                for s in samples
                if s.get("context") == "Sample.Clock"
                and s.get("measurand", DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            )
            activity = activity or clock is not None or inlet_clock is not None
        activity = activity and fresh
        if activity:
            self._last_activity[outlet] = stamp
        if activity and outlet in self._saved:
            self._live[outlet] = self._saved.pop(outlet)
        self._multiphase[outlet] = multi
        if current:
            self._registers[outlet] = current
        # Clock samples and periodic samples share a physical location,
        # but only periodic readings advance the periodic watermark.
        total = clock
        inlet = inlet_clock is not None
        if current and any(self._periodic._periodic_total(s) is not None for s in selected):
            if current.location == "Outlet":
                total = current.highest
            elif current.location == "Inlet":
                inlet = True
        # Voltage may advance activity independently. Only a newer energy
        # observation can displace an outlet, including a clock-only reading.
        last_outlet = self._outlet_time.get(outlet)
        newer = stamp is not None and (last_outlet is None or stamp > last_outlet)
        if total is not None:
            if newer:
                self._outlet_time[outlet] = stamp
            if outlet in self._inlet:
                self._direct.pop(outlet, None)
                self._inlet.discard(outlet)
        elif (
            inlet
            and (last_outlet is None or newer)
            and (not current or current.location == "Inlet")
        ):
            self._inlet.add(outlet)
        result = replace(match, telemetry=tuple(selected), activity=activity)
        if total is None:
            return result
        session = match.session
        if fresh and session.baseline is not None and total < session.baseline - Decimal("0.01"):
            self._direct[outlet] = True
        elif outlet in self._direct and total >= session.baseline:
            self._direct[outlet] = False
        if session.direct or self._direct.get(outlet):
            return replace(result, kwh=total)
        return replace(result, kwh=session.energy(total), register_kwh=total)

    def _earlier_use(self, session: Session, meter_stop: Decimal) -> bool:
        """Look for evidence that a delayed stop belongs to an earlier use of the ID."""
        if session.tx in self._displaced or any(key[0] == session.tx for key in self._receipts):
            return True
        p = session.outlet
        if session.baseline is None or session.direct or self._direct.get(p):
            return False
        # The register never runs backwards, so an earlier session ended at or
        # below this baseline. Equality is only telling once energy has flowed.
        latest = self._registers.get(p)
        used = latest is not None and latest.location == "Outlet"
        used = used and latest.highest > session.baseline
        return meter_stop < session.baseline or (used and meter_stop == session.baseline)

    def stop(
        self,
        tx: int,
        timestamp: str,
        meter_stop: int,
        *,
        generation: int,
        closing=(),
        outlet: Outlet | None = None,
    ) -> Decision:
        """Resolve an OCPP 1.6 stop. Never fall back to an unrelated live port.

        The message names no connector. The host can name the outlet when it
        has evidence of its own that settles an ambiguous or held stop.
        """
        stamp = _stop_time(timestamp)
        if (
            type(tx) is not int
            or tx <= 0
            or type(meter_stop) is not int
            or meter_stop < 0
            or not stamp
        ):
            raise ValueError("Invalid OCPP 1.6 stop")
        # Aware datetime equality handles offsets. Retain the sub-microsecond tail.
        key = (tx, stamp, meter_stop)
        if key in self._receipts or key in self._last.values():
            return Decision(Outcome.DUPLICATE)
        match = self.resolve(tx, outlet)
        session = match.session
        if session is None:
            return match
        p = session.outlet
        # A later boot does not undo a stop. Only a stop received in an earlier
        # generation than the start must belong to a previous use of the ID.
        if generation < self._started_in.get(p, 0):
            return Decision(Outcome.STALE)
        boundary = self._last_activity.get(p)
        # Clock corrections and whole-second stamps make real stops look old.
        # An exact owner closes unless the ID shows signs of an earlier use.
        late = boundary is not None and boundary > stamp
        if late and outlet is None and self._earlier_use(session, Decimal(meter_stop) / 1000):
            return Decision(Outcome.STALE, time_anomaly=True)
        total, phases = final_reading(
            closing, stamp, multiphase="Outlet" in self._multiphase.get(p, ())
        )
        # A closing outlet total can be the first reading after an inlet.
        # Only inferred mode is reset. A host-supplied mode remains authoritative.
        switched = total is not None and p in self._inlet
        inferred = None if switched or session.direct else self._direct.get(p)
        direct = session.direct
        kwh = session.energy(total) if total is not None else None
        # Once the readings disagreed about their mode, meterStop outranks them.
        if not direct and (kwh is None or inferred is not None):
            register = Decimal(meter_stop) / 1000
            energy = session.energy(register)
            if energy is not None:
                total, kwh = register, energy
            elif kwh is None and inferred:
                direct, kwh = True, total
            elif kwh is None:
                total = register
        self._outlet_time.pop(p, None)
        self._inlet.discard(p)
        self._direct.pop(p, None)
        self._live.pop(p, None)
        self._saved.pop(p, None)
        self._started_in.pop(p, None)
        self._last_activity.pop(p, None)
        self._registers.pop(p, None)
        self._multiphase.pop(p, None)
        self._last[p] = key
        self._receipts[key] = p
        if len(self._receipts) > 128:
            del self._receipts[next(iter(self._receipts))]
        return Decision(
            Outcome.CLOSED,
            session,
            kwh,
            register_kwh=None if direct else total,
            phase_kwh=phases,
            time_anomaly=late,
        )
