# Read-only status reporting

[reporting.py](reporting.py) implements the report lifecycle described in
the [2.1.3 MQTT comparison](../../docs/firmware/FIRMWARE-2.1.3-MQTT.md).
It has no device enrolment, broker discovery, network connection,
subscription to remote commands or printer control. The companion
includes it for use by a separately authenticated transport. Neither
the sensor tests nor the handover automatically start a publisher.

## Session interface

1. Construct `Session` with a connected client, an authorised identity
   and explicit `version` and `ver` strings. The client's `publish` takes
   a topic, JSON text, `qos` and `retain`. For QoS 1 it must return a
   handle whose `is_published()` indicates broker acknowledgement.
   Call all session methods on one event loop.
2. Call `connect(shard=..., user=...)` with the current routing record
   each time the transport connects or the binding changes. Missing
   identifiers clear those routes, and subscriptions and pending
   acknowledgements cannot carry over. Call `close()` before a clean
   disconnect or `reset()` on transport loss.
3. Pass only authorised `focus.start`, `focus.renew` and `focus.full`
   requests to `focus`. The selected object map uses arrays of field
   names. An empty array selects all fields permitted by `PUBLIC`.
   Unrecognised objects and fields are refused. Job filenames, local
   paths, service tickets and arbitrary Klipper objects are excluded.
4. Call `observe` regularly with monotonic seconds, a fresh Klippy
   `objects/query` result including `plus4_handover`, a mapping from
   states to `(event, workState)` and the current `bound` flag. Supply
   an independently verified state map. Unknown states and a changed
   print service invalidate the session. For asynchronous focus queries
   use `report` with the original token returned by `focus` to discard
   superseded results. `poll` services summary timers between samples.

The `up/<shard>` route carries retained presence and debounced summaries.
The publisher waits one quiet second, then requires a QoS 1 acknowledgement
within five seconds before remembering a summary. Failure triggers another
attempt after five seconds within the five-minute retry window. A newer
transition supersedes a retry. Missing local job UIDs produce an empty
field. The `u/<userId>` route receives focused `printer_subscribe_status`
updates. The first nonempty sample bypasses rate limiting. Later samples
send changed fields, periodic full snapshots and explicit full requests.

## Evidence and limits

The 2.1.3 static export sets `klipper_status_topic` from `user_notify_topic`
in `decompiled.c` lines 4682–4696 and uses it at line 55859. The summary
uses `moonraker_status_topic` at `coroutines.c` line 29404. The wrapper
fields come from `decompiled.c` lines 51918–52146. The libraries use an
epoch millisecond timestamp and interpret `expireAt` as epoch milliseconds,
`intervalMs` as milliseconds and `fullSyncIntervalSec` as seconds.
Confirm expiry units, version values, identity, state mappings and
presence payloads against an authorised service before deployment.

[Session tests](../tests/test_reporting.py) use an in-memory client.
The [print replay](rehearsal.py) samples a paused virtual SD job in packaged
Klippy and checks that it can report without a UID. These tests do not
verify [account binding or P2P](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md),
a real MQTT broker, phone notifications or cloud service acceptance.
