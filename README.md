# OCPP 1.6 transaction matching

A small, offline experiment for [Mobility House #821](https://github.com/mobilityhouse/ocpp/discussions/821)
and [Home Assistant OCPP #2333](https://github.com/lbbrhzn/ocpp/discussions/2333).

After a restart the UI still showed transaction 4241. The stored meter start
belonged to 4242. Using the UI value gave 189.366 kWh for a 3.901 kWh session.
Which layer should decide whether a stop belongs to a connector?

## Try it

Unzip the source and run this from the directory containing [demo.py](demo.py).
Use Python 3.12 or later. No dependencies, network, credentials or hardware are needed.

```sh
python demo.py
```

```text
Restart    4241 unknown, 4242 closed at 3.901 kWh
Two ports  42 ambiguous, then closed on connector 2 at 3 kWh
Retry      42 duplicate after 3.500 kWh, 43 still matched
```

## The interface under discussion

```python
from decimal import Decimal
from transactions import Outlet, Session, TransactionManager

station = TransactionManager([Outlet(1)])
station.restore(Session(Outlet(1), 4242, Decimal("2959.900")))
assert station.resolve(4241).outcome == "unknown"
assert station.resolve(4242).session.outlet == Outlet(1)
```

Start with [resolve](transactions/manager.py). It asks which connector matches
an ID. It does not change state. Matching a saved record alone cannot prove
the car is charging.

| Evidence | Decision | What the application can do |
| --- | --- | --- |
| One matching record | `matched` | Use that session's baseline |
| No matching record | `unknown` | Wait for more evidence |
| Multiple candidates, no connector | `ambiguous` | Keep all candidates intact. Name the connector once known |
| A different live session owns the named connector, or a reading predates a reboot | `stale` | Discard that work |
| A stop was received before a reboot that the current session started after | `stale` | Leave the session open |
| A stop is older than the last activity and its ID shows signs of an earlier use | `stale` with `time_anomaly` | Hold it. Name the connector to close anyway |
| A previously accepted stop is repeated | `duplicate` | Leave any successor alone |
| A stop has an exact owner | `closed` | Persist the result. Check the clock if `time_anomaly` is set |

The **open question** is whether an optional matching helper belongs in the
Python OCPP library. The energy rules below are included to make wrong matches
observable. They can stay in the application even if matching is shared.

## Contract and limits

- Use one manager per station. The application authenticates the station,
  validates decoded events, serializes calls and owns persistence, retries,
  queues and UI updates. A transaction ID is not a credential. Do not mix
  stations or trust snapshots supplied by a remote charger.
- Restore trusted sessions before processing events. Use `start` for explicit
  new sessions. It returns the session it displaces when that session never
  received a stop, so the application can settle it. A start for an ID that
  was recently closed on the same connector is a late duplicate and raises
  `ValueError`. Unknown or ambiguous stops are never assigned by elimination.
  Replay a held stop only when the application has new evidence. Pass
  `outlet` to `stop` when that evidence identifies the connector.
- The host classifies boot reports. A requested report keeps the timeline.
  A genuine restart calls `boot(requested=False)` before delivering new
  measurements. During an unresolved trigger, hold incoming events in the
  host and deliver them in arrival order once classified. Tag old asynchronous
  work with its original generation. A stop reports a finished transaction,
  so a boot between its receipt and its processing does not invalidate it.
  A reconnect alone is not a boot.
- Supply validated snake_case dictionaries. Send one timestamp per `meter`
  call and combine fragments of that observation. Periodic readings take
  precedence over clock readings. A fresh outlet value more than 0.01 kWh
  below the baseline suggests direct session reporting for that connector.
  This heuristic can misclassify a single bad reading or a meter reset. The
  inferred mode ends when a total reaches the baseline again, so readings of
  a charger that reports session energy are wrong once a session uses more
  than its baseline. Set `Session.direct` for such a charger. A switch from
  inlet to outlet also clears the inferred mode. An undated periodic inlet reading may establish
  location before the first outlet observation after a reboot. It cannot
  establish activity or supersede a dated outlet reading.
- Baselines and results use decimal kWh. OCPP 1.6 `meterStop` uses integer Wh.
  At the exact stop time, an explicit outlet end total or isolated L1/L1-N
  may replace it when no second line phase has been observed on that outlet.
  A second phase counts even when its value is unreadable. After an inferred
  direct reading, `meterStop` minus the baseline takes precedence over the
  end total. The end total counts as session energy only when `meterStop` is
  below the baseline too, or when the host set `Session.direct`.
- Clock corrections and whole-second timestamps can make a real stop older
  than activity already seen, including voltage telemetry. The exact owner is
  still closed and `time_anomaly` is set. The stop is held instead when the
  manager remembers an earlier session with that ID, or when `meterStop` shows
  that the register had not passed this session's baseline. After a reboot there is no activity to compare with
  until the next reading.
- Split phases are reported separately in `phase_kwh`. Inlet readings are
  never substituted for an outlet baseline. A missing result means no
  update. Do not use this experiment for billing.
- The host supplies station-unique transaction IDs. Retry receipts are
  in memory only, limited to 128 recent stops plus the last stop per
  connector. Reused IDs and delayed traffic outside that window are unsafe.
  A new process must rebuild its own trusted state.
- OCPP 2.0.1 is outside this experiment. EVSE-qualified identities and string
  IDs only illustrate the data model. No live charger tests, protocol
  transport, Home Assistant integration or charger commands are included.

## Tests and provenance

Run `python -m pytest -q` with pytest installed. [Matching tests](test_manager.py)
cover restoration, retries and timing. [Recovery tests](test_recovery.py)
exercise the HA OCPP [closing](https://github.com/lbbrhzn/ocpp/pull/2314)
and [reboot](https://github.com/lbbrhzn/ocpp/pull/2325) scenarios.
The manager is independent of both PRs. It uses per-connector reporting modes
and rejects downward corrections at the same timestamp by default.
The host can opt into such corrections with `accept_same_time_corrections=True`.

Derived in part from [lbbrhzn/ocpp](https://github.com/lbbrhzn/ocpp).
See [LICENSE](LICENSE) for the MIT notice.
