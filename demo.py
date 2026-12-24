"""Run three OCPP 1.6 scenarios locally with Python 3.12 or later."""

from decimal import Decimal

from transactions import Outcome, Outlet, Session, TransactionManager

A, B = Outlet(1), Outlet(2)
END = "2026-12-21T17:00:00Z"


def restart():
    station = TransactionManager([A])
    # The UI still shows 4241. Only the durable record goes into the manager.
    station.restore(Session(A, 4242, Decimal("2959.900")))
    generation = station.generation
    late = station.stop(4241, END, 2960000, generation=generation)
    assert late.outcome == Outcome.UNKNOWN
    result = station.stop(4242, END, 2963801, generation=generation)
    assert result.outcome == Outcome.CLOSED and result.kwh == Decimal("3.901")
    print(f"Restart    4241 {late.outcome}, 4242 {result.outcome} at {result.kwh} kWh")


def ambiguity():
    station = TransactionManager([A, B])
    station.restore(Session(A, 42, Decimal(1)))
    station.start(Session(B, 42, Decimal(2)))
    result = station.stop(42, END, 5000, generation=station.generation)
    assert result.outcome == Outcome.AMBIGUOUS
    assert all(station.resolve(42, port).outcome == Outcome.MATCHED for port in (A, B))
    # The application knows from its own records that connector 2 was in use.
    settled = station.stop(42, END, 5000, generation=station.generation, outlet=B)
    assert settled.outcome == Outcome.CLOSED and settled.kwh == Decimal(3)
    assert station.resolve(42).session.outlet == A
    print(
        f"Two ports  42 {result.outcome}, then {settled.outcome} on connector 2 at {settled.kwh} kWh"
    )


def retry():
    station = TransactionManager([A])
    station.start(Session(A, 42, Decimal(1)))
    closing = [
        {
            "timestamp": END,
            "sampled_value": [
                {"context": "Transaction.End", "phase": "L1", "value": "4500", "unit": "Wh"}
            ],
        }
    ]
    result = station.stop(42, END, 5000, closing=closing, generation=station.generation)
    station.start(Session(A, 43, Decimal(5)))
    again = station.stop(42, END, 5000, generation=station.generation)
    assert result.kwh == Decimal("3.5") and again.outcome == Outcome.DUPLICATE
    assert station.resolve(43).outcome == Outcome.MATCHED
    print(f"Retry      42 {again.outcome} after {result.kwh} kWh, 43 still matched")


if __name__ == "__main__":
    restart()
    ambiguity()
    retry()
