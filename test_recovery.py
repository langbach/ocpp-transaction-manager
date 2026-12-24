"""Regression cases adapted from the HA OCPP stop and boot experiments."""

from decimal import Decimal as D

import pytest

from transactions import Outcome, Outlet, Session, TransactionManager

A, B = Outlet(1), Outlet(2)
END = "2026-12-21T17:00:00Z"


def group(second, *samples):
    return {"timestamp": f"2026-12-21T17:00:{second:02d}Z", "sampled_value": list(samples)}


def sample(value, **fields):
    return {"value": str(value), "unit": "kWh", **fields}


def final(value, **fields):
    return sample(value, context="Transaction.End", **fields)


def stop(*groups):
    station = TransactionManager([A])
    station.restore(Session(A, 42, D(1)))
    return station.stop(42, END, 5000, closing=groups, generation=0)


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_select_closing_outlet(phase, split, reverse):
    values = [
        final(4500, unit="Wh", phase=phase),
        final(9, location="Inlet"),
        sample(10),
        final(231, measurand="Voltage", phase="L2", unit="V"),
        final(4, measurand="Current.Import", phase="L2", unit="A"),
        final(5, format="SignedData"),
        final("", phase="L3", measurand="Voltage", unit="V"),
    ]
    if reverse:
        values.reverse()
    groups = [group(0, v) for v in values] if split else [group(0, *values)]
    result = stop(*groups, group(1, final(20)))
    assert result.kwh == D("3.5") and result.register_kwh == D("4.5")
    assert result.phase_kwh == ((phase, D("4.5")),)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("whole", [False, True])
def test_per_phase_evidence(reverse, whole):
    groups = [group(0, final(500, phase="L1", unit="Wh")), group(0, final(2.5, phase="L2"))]
    groups.append(group(0, final(9, location="Inlet", phase="L3")))
    if whole:
        groups.append(group(0, final(4.5)))
    result = stop(*(reversed(groups) if reverse else groups))
    assert result.phase_kwh == (("L1", D("0.5")), ("L2", D("2.5")))
    assert result.kwh == (D("3.5") if whole else D(4))
    assert result.register_kwh == (D("4.5") if whole else D(5))


@pytest.mark.parametrize(
    "bad",
    [
        final(""),
        final("NaN"),
        final(-1),
        final(6, unit="A"),
        final(6, format="SignedData"),
        final(6, phase="L2"),
        final(6, location="Inlet"),
    ],
)
def test_fallback(bad):
    assert stop(group(0, bad)).kwh == 4


@pytest.mark.parametrize("reverse", [True, False])
def test_boot_replay_is_port_local(reverse):
    station = TransactionManager([A, B])
    for port in [B, A] if reverse else [A, B]:
        station.start(Session(port, port.connector, D(100)))
        station.meter(port, port.connector, group(55, sample(101)), generation=0)
    station.boot(requested=False)
    assert station.meter(A, 1, group(1, sample(300)), generation=0).outcome == Outcome.STALE

    def read(port, sec, *samples):
        return station.meter(port, port.connector, group(sec, *samples), generation=1)

    assert read(A, 1, sample(100.2)).kwh == D("0.2")
    clock = read(B, 2, sample(0.5, context="Sample.Clock", phase="L1-N"))
    assert clock.kwh == D("0.5") and clock.register_kwh is None
    assert read(A, 3, sample(100.3)).register_kwh == D("100.3")
    assert read(B, 4, sample(0.6)).kwh == D("0.6")
    station.stop(2, group(5)["timestamp"], 100000, generation=1)
    assert read(A, 6, sample(100.4)).kwh == D("0.4")


@pytest.mark.parametrize("phase", [None, "L1", "L1-N"])
def test_mode_switch_and_clock_precedence(phase):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    assert station.meter(A, 1, group(55, sample(0.5)), generation=0).kwh == D("0.5")
    station.boot(requested=False)

    def read(second, *samples):
        return station.meter(A, 1, group(second, *samples), generation=1)

    assert read(2, sample(101, location="Inlet")).kwh is None
    assert read(3, sample(102)).kwh == 2
    assert read(4, sample(103), sample(0.5, context="Sample.Clock")).kwh == 3
    assert read(2, sample(1, context="Sample.Clock")).kwh is None
    last = read(5, sample(0.98, context="Sample.Clock", phase=phase))
    assert last.kwh == D("0.98") and last.register_kwh is None
    assert read(6, sample(104)).kwh == 4


def test_rollback_does_not_revive_a_stale_total():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(1)))

    def read(sec, value):
        return station.meter(A, 1, group(sec, sample(value)), generation=0)

    assert read(10, 5).kwh == 4
    advanced = read(2, 6)
    assert advanced.kwh == 5 and not advanced.activity
    for second in range(11, 48):
        assert read(second, 4).kwh is None
    assert read(11, 6).kwh is None
    assert read(47, 6).kwh is None
    assert read(48, 7).kwh == 6


@pytest.mark.parametrize("timestamp", [None, "2026-02-30T00:00:00Z"])
def test_missing_clock_never_proves_activity(timestamp):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(1)))
    station.meter(A, 1, group(1, sample(5)), generation=0)
    for value, expected in [(4, None), (6, 5)]:
        result = station.meter(
            A, 1, {"timestamp": timestamp, "sampled_value": [sample(value)]}, generation=0
        )
        assert not result.activity
        assert result.kwh == expected


def test_explicit_direct_energy():
    assert Session(A, 1, D(10), direct=True).energy(D("0.25")) == D("0.25")


@pytest.mark.parametrize("when", ["before", "together"])
@pytest.mark.parametrize("phase", ["L1", "L1-N"])
def test_known_multiphase_outlet(when, phase):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    other = sample(10, phase="L2")
    clock = sample(1, phase=phase, context="Sample.Clock")
    if when == "before":
        station.meter(A, 1, group(1, other), generation=0)
        report = group(2, clock)
    else:
        report = group(2, clock, other)
    assert station.meter(A, 1, report, generation=0).kwh is None
    assert station.meter(A, 1, group(3, sample(102)), generation=0).kwh == 2
    result = station.stop(
        1, group(4)["timestamp"], 105000, generation=0, closing=[group(4, final(101, phase=phase))]
    )
    assert result.kwh == 5
    assert result.phase_kwh == ((phase, D(101)),)


@pytest.mark.parametrize("context", ["Sample.Periodic", "Sample.Clock"])
def test_voltage_activity_after_stop_is_reported(context):
    station = TransactionManager([A])
    station.restore(Session(A, 1, D(1)))
    data = group(2, sample(231, measurand="Voltage", unit="V", context=context))
    assert station.meter(A, 1, data, generation=0).activity
    result = station.stop(1, END, 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and result.time_anomaly


def test_new_session_clears_phase_history():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(1)))
    station.meter(A, 1, group(1, sample(12, phase="L2")), generation=0)
    station.start(Session(A, 2, D(1)))
    observed = station.meter(
        A, 2, group(2, sample(2, phase="L1", context="Sample.Clock")), generation=0
    )
    assert observed.kwh == 1


@pytest.mark.parametrize("inlet_context", ["Sample.Periodic", "Sample.Clock"])
@pytest.mark.parametrize("outlet_context", ["Sample.Periodic", "Sample.Clock"])
@pytest.mark.parametrize("explicit", [False, True])
def test_location_switch_after_boot(inlet_context, outlet_context, explicit):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100), direct=explicit))
    station.meter(A, 1, group(55, sample(1)), generation=0)
    station.boot(requested=False)
    inlet = group(1, sample(101, location="Inlet", context=inlet_context))
    station.meter(A, 1, inlet, generation=1)
    reading = group(2, sample(102, context=outlet_context))
    result = station.meter(A, 1, reading, generation=1)
    assert result.kwh == (102 if explicit else 2)
    assert result.register_kwh == (None if explicit else 102)


def test_first_outlet_clock_does_not_fix_the_mode():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    station.meter(A, 1, group(1, sample(101, location="Inlet")), generation=0)
    clock = group(2, sample(1, context="Sample.Clock"))
    assert station.meter(A, 1, clock, generation=0).kwh == 1
    assert station.meter(A, 1, group(3, sample(102)), generation=0).kwh == 2


@pytest.mark.parametrize("seconds,expected", [(1, 5), (2, 5), (3, 1)])
@pytest.mark.parametrize("reverse", [True, False])
def test_split_phase_history_in_stop(seconds, expected, reverse):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    groups = [group(seconds, sample(1, phase="L2")), group(2, final(101, phase="L1"))]
    result = station.stop(
        1,
        group(2)["timestamp"],
        105000,
        generation=0,
        closing=iter(groups[::-1] if reverse else groups),
    )
    assert result.kwh == expected
    assert result.phase_kwh == (("L1", D(101)),)


@pytest.mark.parametrize("first_outlet_is_stop", [False, True])
def test_inlet_after_newer_voltage(first_outlet_is_stop):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    station.meter(A, 1, group(55, sample(1)), generation=0)
    station.boot(requested=False)
    voltage = group(3, sample(231, measurand="Voltage", unit="V"))
    assert station.meter(A, 1, voltage, generation=1).activity
    inlet = group(2, sample(101, location="Inlet"))
    assert not station.meter(A, 1, inlet, generation=1).activity
    if not first_outlet_is_stop:
        assert station.meter(A, 1, group(4, sample(102)), generation=1).kwh == 2
    end = group(5, final(103))
    result = station.stop(1, end["timestamp"], 105000, generation=1, closing=[end])
    assert result.kwh == 3 and result.register_kwh == 103


@pytest.mark.parametrize("first_outlet_is_stop", [False, True])
@pytest.mark.parametrize("inlet_time", [2, 3])
def test_inlet_cannot_displace_newer_outlet_energy(first_outlet_is_stop, inlet_time):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    clock = group(3, sample(1, context="Sample.Clock"))
    assert station.meter(A, 1, clock, generation=0).kwh == 1
    inlet = group(inlet_time, sample(101, location="Inlet"))
    assert not station.meter(A, 1, inlet, generation=0).activity
    if not first_outlet_is_stop:
        assert station.meter(A, 1, group(4, sample(2)), generation=0).kwh == 2
    end = group(5, final(3))
    result = station.stop(1, end["timestamp"], 3000, generation=0, closing=[end])
    assert result.kwh == 3 and result.register_kwh is None


@pytest.mark.parametrize("timestamp", [None, "invalid"])
@pytest.mark.parametrize("prior_outlet", [False, True])
def test_undated_inlet_after_reboot(timestamp, prior_outlet):
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    station.meter(A, 1, group(55, sample(1)), generation=0)
    station.boot(requested=False)
    if prior_outlet:
        station.meter(A, 1, group(1, sample(1, context="Sample.Clock")), generation=1)
    inlet = group(2, sample(101, location="Inlet"))
    inlet["timestamp"] = timestamp
    assert not station.meter(A, 1, inlet, generation=1).activity
    end = group(3, final(1.5))
    result = station.stop(1, end["timestamp"], 1500, generation=1, closing=[end])
    assert result.kwh == (D("1.5") if prior_outlet else None)


@pytest.mark.parametrize(
    "peer", [{"value": ""}, {"value": "nan"}, {"value": "6", "unit": "A"}, {"format": "SignedData"}]
)
@pytest.mark.parametrize("split", [False, True])
def test_unreadable_peer_phase_cannot_promote_closing_l1(peer, split):
    """meterStop holds all three phases. An isolated L1 would report 4 kWh."""
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    values = [final(104, phase="L1"), {**final(1, phase="L2"), **peer}]
    closing = [group(4, v) for v in values] if split else [group(4, *values)]
    result = station.stop(1, group(4)["timestamp"], 112000, generation=0, closing=closing)
    assert result.kwh == 12 and result.register_kwh == 112
    assert result.phase_kwh == (("L1", D(104)),)


@pytest.mark.parametrize("low", [[0], [0, 0.2, 0.4]])
@pytest.mark.parametrize("closing", [[], [group(9, final(2963.801))]])
def test_low_readings_do_not_make_the_lifetime_register_session_energy(low, closing):
    station = TransactionManager([A])
    station.start(Session(A, 1, D("2959.900")))

    def read(second, value):
        return station.meter(A, 1, group(second, sample(value)), generation=0)

    assert read(1, 2960.5).kwh == D("0.6")
    for second, value in enumerate(low, 2):
        read(second, value)
    recovered = read(6, 2961.5)
    assert recovered.kwh == D("1.6") and recovered.register_kwh == D("2961.5")
    result = station.stop(1, group(9)["timestamp"], 2963801, generation=0, closing=closing)
    assert result.kwh == D("3.901") and result.register_kwh == D("2963.801")


@pytest.mark.parametrize("closing", [[], [group(9, final(2963.801))], [group(9, final(0))]])
def test_meter_stop_counts_when_the_last_reading_was_low(closing):
    station = TransactionManager([A])
    station.start(Session(A, 1, D("2959.900")))
    station.meter(A, 1, group(1, sample(0)), generation=0)
    result = station.stop(1, group(9)["timestamp"], 2963801, generation=0, closing=closing)
    assert result.kwh == D("3.901") and result.register_kwh == D("2963.801")


def direct_charger():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(100)))
    for second, value in enumerate([0.5, 1, 1.5], 1):
        result = station.meter(A, 1, group(second, sample(value)), generation=0)
        assert result.kwh == D(str(value)) and result.register_kwh is None
    return station


def test_session_energy_is_still_recognised_until_stop():
    end = group(9, final(2))
    result = direct_charger().stop(1, end["timestamp"], 2000, generation=0, closing=[end])
    assert result.kwh == 2 and result.register_kwh is None
    # Without a closing total, the last reading remains the only evidence.
    assert direct_charger().stop(1, end["timestamp"], 2000, generation=0).kwh is None


def test_meter_stop_corrects_session_energy_that_passed_the_baseline():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(10)))
    assert station.meter(A, 1, group(1, sample(9)), generation=0).kwh == 9
    station.meter(A, 1, group(2, sample(11)), generation=0)
    end = group(9, final(12))
    assert station.stop(1, end["timestamp"], 22000, generation=0, closing=[end]).kwh == 12


def test_host_supplied_direct_mode_is_never_left():
    station = TransactionManager([A])
    station.start(Session(A, 1, D(10), direct=True))
    assert station.meter(A, 1, group(1, sample(9)), generation=0).kwh == 9
    assert station.meter(A, 1, group(2, sample(11)), generation=0).kwh == 11
    end = group(9, final(12))
    assert station.stop(1, end["timestamp"], 22000, generation=0, closing=[end]).kwh == 12
