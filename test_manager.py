"""Public coordinator scenarios adapted from the pinned OCPP regression files."""

from decimal import Decimal as D

import pytest
from transactions import Outcome, Outlet, Session, TransactionManager
from transactions.timing import _stop_time

A, B = Outlet(1), Outlet(2)
END = "2026-12-18T07:15:00Z"


@pytest.fixture
def hub():
    return TransactionManager([A, B])


def bucket(sec, kwh, **fields):
    return {
        "timestamp": f"2026-12-18T07:14:{sec:02d}Z",
        "sampled_value": [{"unit": "kWh", "value": str(kwh), **fields}],
    }


def test_2327_stop_before_meter(hub):
    """The persisted 4242 start wins over a stale UI value of 2774.435."""
    hub.restore(Session(A, 4242, D("2959.900")))
    assert hub.resolve(4241).outcome == Outcome.UNKNOWN
    result = hub.stop(4242, END, 2963801, generation=0)
    assert result.outcome == Outcome.CLOSED
    assert result.kwh == D("3.901")


@pytest.mark.parametrize("peer,reuse", [(True, False), (False, True), (True, True), (False, False)])
def test_2314_stop_retry(hub, peer, reuse):
    hub.start(Session(A, 42, D(1)))
    if peer:
        hub.start(Session(B, 43, D(2)))
    assert hub.stop(42, END, 5000, generation=0).kwh == 4
    if reuse:
        hub.start(Session(A, 44, D(6)))
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.DUPLICATE
    assert (hub.resolve(44).session is not None) == reuse
    assert (hub.resolve(43).session is not None) == peer


@pytest.mark.parametrize("phase,energy", [(None, "3.5"), ("L1", "3.5"), ("L1-N", "3.5")])
def test_exact_owner_priority(hub, phase, energy):
    hub.start(Session(A, 4242, D(1)))
    g = bucket(0, "4.5", context="Transaction.End", phase=phase)
    g["timestamp"] = END
    assert hub.stop(4242, END, 5000, generation=0, closing=[g]).kwh == D(energy)


def test_unknown_and_conflicting_owners(hub):
    hub.start(Session(A, 42, D(1)))
    assert hub.stop(43, END, 5000, generation=0).outcome == Outcome.UNKNOWN
    hub.restore(Session(B, 42, D(2)))
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.AMBIGUOUS
    assert hub.resolve(42, B).session.baseline == 2
    assert hub.resolve(42, A).session.baseline == 1


@pytest.mark.parametrize("restored", [True, False])
def test_2325_late_register(hub, restored):
    session = Session(A, 71, D("2437.54"))
    (hub.restore if restored else hub.start)(session)
    assert hub.meter(A, 71, bucket(13, "2437.55"), generation=0).kwh == D("0.01")
    delayed = bucket(2, "2437.52")
    voltage = {"measurand": "Voltage", "unit": "V", "value": "231"}
    delayed["sampled_value"].append(voltage)
    hub.boot(requested=True)
    late = hub.meter(A, 71, delayed, generation=0)
    assert late.telemetry == (voltage,)
    assert late.kwh is None and not late.activity
    assert hub.meter(A, 71, bucket(20, "2437.56"), generation=0).kwh == D("0.02")


def test_phase_evidence_is_session_scoped(hub):
    hub.start(Session(A, 1, D(1)))
    hub.meter(A, 1, bucket(1, 2), generation=0)
    hub.meter(A, 1, bucket(2, 2, phase="L2"), generation=0)
    assert hub.meter(A, 1, bucket(3, 3, phase="L1"), generation=0).kwh is None
    hub.start(Session(A, 2, D(1)))
    hub.meter(A, 2, bucket(1, 2), generation=0)
    assert hub.meter(A, 2, bucket(3, 3, phase="L1"), generation=0).kwh == 2


def test_2310_elapsed(hub):
    session = Session(A, 5, D(2), 1700000000, estimated=True)
    hub.restore(session)
    assert hub.resolve(5).session.estimated
    assert session.minutes(1700003600) == 60
    assert session.minutes(1699999999) == 0
    assert Session(A, 6, None).minutes(100) is None


def test_future_identity_shape():
    a, b = Outlet(1, 1), Outlet(1, 2)
    hub = TransactionManager([a, b])
    hub.start(Session(a, "42", None))
    hub.start(Session(b, 42, D(0)))
    assert hub.resolve("42").session.outlet == a
    assert hub.resolve(42).session.outlet == b
    assert hub.resolve(True).outcome == Outcome.UNKNOWN


def test_real_boot_and_stale_tasks(hub):
    hub.start(Session(A, 1, D(1)))
    hub.meter(A, 1, bucket(55, 4), generation=0)
    hub.boot(requested=False)
    assert hub.meter(A, 1, bucket(56, 5), generation=0).outcome == Outcome.STALE
    assert hub.meter(A, 1, bucket(2, 2), generation=1).kwh == 1
    late = hub.stop(1, bucket(1, 2)["timestamp"], 3000, generation=1)
    assert late.outcome == Outcome.CLOSED and late.time_anomaly and late.kwh == 2


def test_late_restore_and_replacement(hub):
    hub.restore(Session(A, 1, D(2)))
    hub.start(Session(A, 2, D(3)))
    with pytest.raises(ValueError):
        hub.restore(Session(A, 1, D(2)))
    assert hub.meter(A, 1, bucket(10, 4), generation=0).outcome == Outcome.STALE
    assert hub.stop(1, END, 4000, generation=0).outcome == Outcome.UNKNOWN
    assert hub.stop(2, END, 2000, generation=0).kwh is None


def test_direct_session_cannot_leak_to_other_port(hub):
    hub.start(Session(A, 1, None, direct=True))
    hub.start(Session(B, 2, D(2)))
    assert hub.meter(A, 1, bucket(1, 4), generation=0).kwh == 4
    assert hub.meter(B, 2, bucket(1, 4), generation=0).kwh == 2
    assert hub.stop(1, END, 99999, generation=0).kwh is None
    assert hub.stop(2, END, 5000, generation=0).kwh == 3


def test_fractional_time_boundary():
    assert _stop_time("2026-12-18T07:15:00.12345671Z") < _stop_time(
        "2026-12-18T08:15:00.12345672+01:00"
    )


@pytest.mark.parametrize("value", [True, 0, -1, None, "", 1.5])
def test_invalid_identity(value):
    with pytest.raises(ValueError):
        Session(A, value, D(1))


def test_receipt_horizon(hub):
    hub.start(Session(A, 1, None))
    hub.stop(1, END, 1000, generation=0)
    for tx in range(2, 140):
        hub.start(Session(B, tx, None))
        hub.stop(tx, END, 1000, generation=0)
    assert hub.stop(1, END, 1000, generation=0).outcome == Outcome.DUPLICATE
    assert hub.stop(2, END, 1000, generation=0).outcome == Outcome.UNKNOWN


@pytest.mark.parametrize(
    "stamp", ["2026-12-18T07:15:00.000Z", "2026-12-18T08:15:00+01:00", "2026-12-18t07:15:00z"]
)
def test_normalized_retry_cannot_close_reused_id(hub, stamp):
    hub.start(Session(A, 42, D(1)))
    hub.stop(42, END, 5000, generation=0)
    hub.start(Session(B, 42, D(3)))
    assert hub.stop(42, stamp, 5000, generation=0).outcome == Outcome.DUPLICATE
    assert hub.resolve(42).session.outlet == B
    assert hub.stop(42, "2026-12-18T07:15:00.0000001Z", 5000, generation=0).kwh == 2


@pytest.mark.parametrize("batch", [True, False])
def test_equal_timestamp_never_moves_backwards(hub, batch):
    hub.start(Session(A, 42, D(1)))
    first = bucket(1, 5)
    lower = bucket(1, 3)
    if batch:
        first["sampled_value"].extend(lower["sampled_value"])
    assert hub.meter(A, 42, first, generation=0).kwh == 4
    for report in [lower, bucket(1, 5)]:
        result = hub.meter(A, 42, report, generation=0)
        assert not result.activity
        assert result.kwh is None
    assert hub.meter(A, 42, bucket(1, 6), generation=0).kwh == 5


def test_invalid_inputs_and_duplicate_start(hub):
    for make in [
        lambda: Outlet(0),
        lambda: Outlet(1, 0),
        lambda: TransactionManager([]),
        lambda: Session(None, 1, None),
        lambda: Session(A, 1, D("NaN")),
        lambda: Session(A, 1, None, estimated="false"),
        lambda: Session(A, 1, None, started=True),
        lambda: hub.start(Session(Outlet(3), 1, None)),
        lambda: hub.stop(1, "invalid", 1000, generation=0),
    ]:
        with pytest.raises(ValueError):
            make()
    session = Session(A, 1, D(1))
    hub.start(session)
    hub.start(session)
    with pytest.raises(ValueError):
        hub.start(Session(A, 1, None))
    with pytest.raises(ValueError):
        hub.meter(None, 1, bucket(1, 1), generation=0)
    with pytest.raises(ValueError):
        hub.meter(A, 1, bucket(1, 1, context="Transaction.End"), generation=0)
    assert hub.resolve(1).session == session


def test_2325_equal_instant_correction():
    hub = TransactionManager([A], accept_same_time_corrections=True)
    hub.start(Session(A, 1, D(100)))
    assert hub.meter(A, 1, bucket(13, 101), generation=0).kwh == 1
    assert hub.meter(A, 1, bucket(2, 101), generation=0).kwh is None
    assert hub.meter(A, 1, bucket(5, 99), generation=0).kwh is None
    assert hub.meter(A, 1, bucket(13, "100.5"), generation=0).kwh == D("0.5")


def test_legacy_and_conservative_owner_rules():
    from transactions.common import owners

    assert owners(0, {A: 0}, {B: 0}) == set()
    assert owners(42, {A: 42}, {B: 42}) == {A, B}
    assert owners(42, {A: 42}, {B: 42}, prefer_live=True) == {A}


@pytest.mark.parametrize("kind", ["Inlet", "Voltage", "Outlet"])
def test_activity_after_stop_is_reported_on_closure(hub, kind):
    hub.start(Session(A, 42, D(1)))
    hub.meter(A, 42, bucket(10, 4), generation=0)
    report = (
        bucket(14, 231, measurand="Voltage", unit="V")
        if kind == "Voltage"
        else bucket(14, 5, location=kind)
    )
    assert hub.meter(A, 42, report, generation=0).activity
    assert not hub.meter(A, 42, report, generation=0).activity
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and result.time_anomaly
    assert result.kwh == 4
    assert hub.resolve(42).outcome == Outcome.UNKNOWN


def test_lowercase_utc_keeps_clock_boundary(hub):
    hub.start(Session(A, 42, D(1)))
    report = bucket(14, 5)
    report["timestamp"] = report["timestamp"].lower()
    assert hub.meter(A, 42, report, generation=0).kwh == 4
    assert hub.meter(A, 42, bucket(14, 3), generation=0).kwh is None
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and result.time_anomaly


def test_voltage_without_register_is_not_repeat_activity(hub):
    hub.start(Session(A, 1, D(1)))
    report = bucket(1, 231, measurand="Voltage", unit="V")
    assert hub.meter(A, 1, report, generation=0).activity
    assert not hub.meter(A, 1, report, generation=0).activity
    hub.boot(requested=False)
    assert hub.meter(A, 1, report, generation=1).activity


def test_phase_activity_is_reported_without_becoming_energy(hub):
    hub.start(Session(A, 42, D(1)))
    assert hub.meter(A, 42, bucket(10, 4), generation=0).kwh == 3
    group = bucket(14, 2, phase="L1")
    group["sampled_value"].append({"value": "3000", "phase": "L2"})
    result = hub.meter(A, 42, group, generation=0)
    assert result.activity and result.kwh is None
    assert not hub.meter(A, 42, group, generation=0).activity
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and result.time_anomaly
    assert result.kwh == 4


def test_invalid_phase_does_not_invalidate_stop(hub):
    hub.start(Session(A, 42, D(1)))
    hub.meter(A, 42, bucket(10, 4), generation=0)
    assert not hub.meter(A, 42, bucket(14, "nan", phase="L2"), generation=0).activity
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and not result.time_anomaly


@pytest.mark.parametrize("prior", [True, False])
@pytest.mark.parametrize("location", ["Outlet", "Inlet"])
@pytest.mark.parametrize("phase", ["L1", "L2", "L3-N"])
@pytest.mark.parametrize("value", ["2", "nan", "-1", "bad"])
def test_activity_independent_of_register_selection(hub, prior, location, phase, value):
    hub.restore(Session(A, 42, D(1)))
    if prior:
        hub.meter(A, 42, bucket(10, 4), generation=0)
    result = hub.meter(A, 42, bucket(14, value, phase=phase, location=location), generation=0)
    assert result.activity == (value == "2")
    assert result.kwh is None
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED
    assert result.time_anomaly == (value == "2")


def test_implausible_final_reading_preserves_stop_fallback(hub):
    hub.start(Session(A, 1, D(100)))
    group = bucket(1, 99, context="Transaction.End")
    group["timestamp"] = END
    assert hub.stop(1, END, 105000, generation=0, closing=[group]).kwh == 5


@pytest.mark.parametrize(
    ("value", "fields"),
    [
        ("2", {"format": "SignedData"}),
        ("nan", {"measurand": "Voltage", "unit": "V"}),
        ("bad", {"measurand": "Voltage", "unit": "V"}),
    ],
)
def test_unusable_telemetry_is_not_activity(hub, value, fields):
    hub.restore(Session(A, 1, D(1)))
    result = hub.meter(A, 1, bucket(14, value, **fields), generation=0)
    assert not result.activity and not result.telemetry
    closed = hub.stop(1, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert closed.outcome == Outcome.CLOSED and not closed.time_anomaly


@pytest.mark.parametrize(
    "peer", [{"value": "nan"}, {"format": "SignedData", "value": "5"}, {"value": "2__3"}]
)
def test_bad_peer_phase_cannot_promote_l1(hub, peer):
    hub.start(Session(A, 42, D(1)))
    hub.meter(A, 42, bucket(10, 4), generation=0)
    report = bucket(14, 5, phase="L1")
    report["sampled_value"].append({"phase": "L2", **peer})
    decision = hub.meter(A, 42, report, generation=0)
    assert decision.activity
    assert decision.kwh is None


def test_invalid_voltage_format_cannot_block_stop(hub):
    hub.start(Session(A, 42, D(1)))
    assert not hub.meter(
        A, 42, bucket(14, "2__3", measurand="Voltage", unit="V"), generation=0
    ).activity
    result = hub.stop(42, bucket(12, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and not result.time_anomaly


def test_neutral_alone_does_not_establish_a_second_phase(hub):
    hub.start(Session(A, 42, D(1)))
    hub.meter(A, 42, bucket(10, 4), generation=0)
    neutral = hub.meter(A, 42, bucket(11, 0, phase="N"), generation=0)
    assert neutral.kwh is None
    assert hub.meter(A, 42, bucket(12, 5, phase="L1-N"), generation=0).kwh == 4


@pytest.mark.parametrize("saved", [True, False])
def test_start_reports_displaced_unclosed_session(hub, saved):
    old = Session(A, 42, D(1))
    assert (hub.restore if saved else hub.start)(old) is None
    assert hub.start(Session(B, 7, D(1))) is None
    assert hub.start(Session(A, 43, D(5))) == old
    assert hub.start(Session(A, 43, D(5))) is None
    hub.stop(43, END, 6000, generation=0)
    assert hub.start(Session(A, 44, D(6))) is None


def test_start_confirming_a_restored_session_displaces_nothing(hub):
    hub.restore(Session(A, 42, D(1), estimated=True))
    assert hub.start(Session(A, 42, D(1))) is None


def test_late_duplicate_start_cannot_reopen_a_closed_id(hub):
    hub.start(Session(A, 42, D(1)))
    hub.stop(42, END, 5000, generation=0)
    with pytest.raises(ValueError, match="already closed"):
        hub.start(Session(A, 42, D(1)))
    assert hub.resolve(42).outcome == Outcome.UNKNOWN
    successor = Session(A, 43, D(5))
    hub.start(successor)
    with pytest.raises(ValueError, match="already closed"):
        hub.start(Session(A, 42, D(1)))
    assert hub.resolve(43).session == successor
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.DUPLICATE


def test_last_closed_id_is_remembered_beyond_the_receipt_window(hub):
    hub.start(Session(A, 1, None))
    hub.stop(1, END, 1000, generation=0)
    for tx in range(2, 140):
        hub.start(Session(B, tx, None))
        hub.stop(tx, END, 1000, generation=0)
    with pytest.raises(ValueError, match="already closed"):
        hub.start(Session(A, 1, None))


def test_host_can_settle_an_ambiguous_stop(hub):
    hub.restore(Session(B, 42, D(3)))
    hub.start(Session(A, 42, D(1)))
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.AMBIGUOUS
    result = hub.stop(42, END, 5000, generation=0, outlet=A)
    assert result.outcome == Outcome.CLOSED and result.session.outlet == A
    assert result.kwh == 4
    assert hub.resolve(42).session.outlet == B
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.DUPLICATE


def test_named_outlet_never_overrides_the_transaction_id(hub):
    hub.start(Session(A, 42, D(1)))
    assert hub.stop(43, END, 5000, generation=0, outlet=A).outcome == Outcome.STALE
    assert hub.stop(42, END, 5000, generation=0, outlet=B).outcome == Outcome.UNKNOWN
    assert hub.resolve(42).session.outlet == A


def test_boot_between_receipt_and_processing_does_not_lose_the_stop(hub):
    """A stop reports a finished transaction. A later boot cannot undo it."""
    hub.start(Session(A, 42, D(1)))
    received = hub.generation
    hub.boot(requested=False)
    result = hub.stop(42, END, 5000, generation=received)
    assert result.outcome == Outcome.CLOSED and result.kwh == 4
    assert hub.resolve(42).outcome == Outcome.UNKNOWN


def test_retry_after_boot_is_duplicate_for_either_generation(hub):
    hub.start(Session(A, 42, D(1)))
    hub.stop(42, END, 5000, generation=0)
    hub.boot(requested=False)
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.DUPLICATE
    assert hub.stop(42, END, 5000, generation=1).outcome == Outcome.DUPLICATE


def test_stop_received_before_the_session_started_cannot_close_it(hub):
    hub.start(Session(B, 42, D(1)))
    hub.boot(requested=False)
    hub.start(Session(B, 43, D(2)))
    hub.start(Session(A, 42, D(3)))
    assert hub.stop(42, END, 5000, generation=0).outcome == Outcome.STALE
    assert hub.resolve(42).session.outlet == A
    assert hub.stop(42, END, 5000, generation=1).kwh == 2


@pytest.mark.parametrize("stamp", ["2026-12-18T06:55:00Z", "2026-12-18T07:14:14Z"])
def test_exact_owner_closes_despite_a_corrected_or_truncated_clock(hub, stamp):
    hub.start(Session(A, 42, D(1)))
    report = bucket(14, 5)
    report["timestamp"] = "2026-12-18T07:14:14.400Z"
    hub.meter(A, 42, report, generation=0)
    result = hub.stop(42, stamp, 5500, generation=0)
    assert result.outcome == Outcome.CLOSED and result.time_anomaly
    assert result.kwh == D("4.5")
    again = hub.stop(42, stamp, 5500, generation=0)
    assert again.outcome == Outcome.DUPLICATE and not again.time_anomaly


def test_normal_stop_has_no_time_anomaly(hub):
    hub.start(Session(A, 42, D(1)))
    hub.meter(A, 42, bucket(14, 5), generation=0)
    assert not hub.stop(42, END, 5000, generation=0).time_anomaly


@pytest.mark.parametrize("meter_stop", [4000, 5000])
def test_register_shows_delayed_stop_belongs_to_an_earlier_use(hub, meter_stop):
    """The stop of an earlier 42 cannot exceed the start value of this one."""
    hub.start(Session(A, 42, D(5)))
    hub.meter(A, 42, bucket(14, 6), generation=0)
    held = hub.stop(42, bucket(2, 1)["timestamp"], meter_stop, generation=0)
    assert held.outcome == Outcome.STALE and held.time_anomaly
    assert hub.resolve(42).session.outlet == A
    assert hub.stop(42, END, 7000, generation=0).kwh == 2


@pytest.mark.parametrize("closed", [True, False])
def test_delayed_stop_is_held_when_the_id_was_used_before(hub, closed):
    """Registers of two connectors are unrelated, so meterStop proves nothing."""
    hub.start(Session(A, 42, D(100)))
    if closed:
        hub.stop(42, bucket(1, 1)["timestamp"], 101000, generation=0)
    else:
        hub.start(Session(A, 43, D(104)))
    hub.start(Session(B, 42, D(5)))
    hub.meter(B, 42, bucket(14, 6), generation=0)
    delayed = bucket(2, 1)["timestamp"]
    held = hub.stop(42, delayed, 104000, generation=0)
    assert held.outcome == Outcome.STALE and held.time_anomaly
    assert hub.resolve(42).session.outlet == B
    # The host can still settle it with evidence of its own.
    assert hub.stop(42, delayed, 7000, generation=0, outlet=B).kwh == 2


def test_zero_energy_session_closes_despite_a_time_anomaly(hub):
    hub.start(Session(A, 42, D(5)))
    hub.meter(A, 42, bucket(14, 5), generation=0)
    result = hub.stop(42, bucket(2, 1)["timestamp"], 5000, generation=0)
    assert result.outcome == Outcome.CLOSED and result.kwh == 0
