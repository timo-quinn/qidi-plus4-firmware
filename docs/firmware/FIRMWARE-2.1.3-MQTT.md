# Plus4 2.1.3 vs. 2.1.1 Moonraker MQTT

[Firmware comparison](FIRMWARE-2.1.3.md) · [Routine pairs](../../analysis/firmware/2.1.3/mqtt-routines.csv) · [Constants and call sites](../../analysis/firmware/2.1.3/mqtt-diff.json)

Two changes in `moonraker/components/mqtt.so` affect what a client can see.
**Status summaries can skip intermediate states** while Moonraker waits for
a quiet second and retries a failed publish. **A new focused subscription
can get a full snapshot immediately**, even if nothing on the printer
changes. The module also drops its previous MQTT last will.

This comparison uses the ARM64 Cython extensions from the official Plus4
USB packages. The 2.1.1 module also matches the
[earlier OTA sample](FIRMWARE-2.1.1.md). All other Moonraker files in
the two USB packages match by SHA-256. The release comparison is static.
The [startup investigation](#missing-job-uid-at-startup) also uses
read-only observations from one Plus4. No broker or app was tested.

## Summary delivery

| Step | 2.1.1 | 2.1.3 |
| --- | --- | --- |
| Trigger | Check state and publish immediately if it changed. | Restart a one-second timer. Read the latest state when it fires. |
| Change detection | Compare `workState`, `event_type` and `online` with `last_summary`. | Also consider a change in account binding for the `summary` event. |
| Publish | Use the configured QoS and ignore the returned future. | Request QoS 1 and wait up to five seconds for the publish future. |
| Remember the state | Write `last_summary` before publishing. | Write it after normal completion and clear the retry deadline. |
| Failure | No retry loop in the summary method. | On a publish exception or timeout, request a retry after five seconds within a 300-second window. |

In both builds, connection changes, Klipper lifecycle callbacks and
`_status_update` call `_check_and_publish_summary`. In 2.1.3 this method
stops and starts `summary_publish_timer`. The new `_handle_summary_timer`
coroutine recomputes the state on each attempt. Several quick transitions
can therefore produce a single message, or none if the state returns to
the last recorded value. The timer holds no queue of snapshots.

The event names remain `summary`, `jobState` and `klipper`. The data
contains `online` and `workState`. Only `summary` gains a `bind` field,
taken from `_is_account_bound()`. The `jobState` event still includes
`job.failCause` and `job.uid`. The new code remembers `bind` for all
three events, but a binding change alone triggers only `summary`.

### What the acknowledgement covers

Both builds already track pending acknowledgements by message ID in
`publish_topic` and resolve futures in `_on_publish`. The new timer uses
that machinery with `asyncio.wait_for` on `moonraker_status_topic`.
The configured `default_qos` still falls back to 0. The explicit QoS 1
applies to this summary path. Completion does not establish that an app
received or displayed the message.

- A disconnected check just before publishing skips the attempt without
  recording the snapshot or opening a retry window.
- The first ordinary publish failure sets a deadline using the event
  loop clock. Subsequent failures check that deadline. Once it has
  expired the handler logs abandonment and clears it. Cancellation
  takes a separate path around retry scheduling.
- A fresh trigger resets the deadline. If a trigger arrives during an
  attempt, the one-second restart takes priority over the retry delay.
  The callback schedules relative to its `eventtime`. The five seconds
  are a requested delay and the five minutes are checked after a failure.
  Neither is a measured delivery time or a hard end-to-end limit.

For the instruction-level evidence, see `summary_constants` in the
[call-site index](../../analysis/firmware/2.1.3/mqtt-diff.json).
In the 2.1.1 `decompiled.c`, the state write at lines 37629–37650
precedes the publish at 37902. In the 2.1.3 `coroutines.c`, the wait
at 29382–29626 precedes the successful write at 30925. These references
use fresh exports of both builds.

## Focused Klipper status

A client can use `focus.start` to request updates for selected Klipper
objects and fields. In 2.1.1 the command marked a full sync pending.
`_sync_klipper_subscription` passed the object map to
`subscribe_from_transport` and discarded the returned status. A later
update had to pass the interval and field checks before the publisher
could collect a full report from Klipper's subscription cache.

In 2.1.3 the subscription coroutine handles the first report itself.

1. It sets `_focus_need_full_sync` and saves the current `focus_objects`
   mapping. With no objects it returns early. For a nonempty mapping it
   builds a new request, converting each empty field list to `None`.
   For example, `{"extruder": []}` now requests every field of that
   object. A nonempty list still selects individual fields.
2. It awaits the subscription and keeps the returned status. Only the
   same mapping object may clear the pending flag on success or error.
   This guards against a previous request finishing after a replacement
   subscription. While the flag is set, ordinary publications are held.
3. If the mapping still matches and MQTT is connected, it passes the
   result and current loop time to `_publish_status_update` with
   `initial_full=True`. This path still requires active focus. It skips
   the ordinary rate limit and incremental filter. An empty status
   produces no message.
4. For a nonempty initial snapshot, the publisher records the last
   report time in milliseconds and the last full sync time in seconds.
   It clears the MQTT batching cache `status_cache` before publishing.
   Later periodic reports and explicit `focus.full` requests still use
   `_collect_focus_full_status` and Klipper's separate subscription cache.

The new mapping and result handling are visible at lines 54992–55167 and
55812–56130 of `coroutines.c`. The unchanged Moonraker files explain the
effect. In `components/klippy_connection.py` lines 695–719, `None` selects
all fields, while a list selects just its members. In
`components/klippy_apis.py` lines 493–507, the transport receives the
resulting status dictionary. The original empty list selected no fields.

## Topics and presence

Startup and reconnect now call the same `_apply_report_topics` helper.
Configured destinations retain the two existing groups.

| Destination | Reports |
| --- | --- |
| `up/<shard>` | API responses, Moonraker traffic, status updates and status summaries |
| `u/<userId>` | Moonraker events, Klipper status and job-state changes |

On reconnect, 2.1.1 skipped a group when the database value was empty,
which could leave a previous destination in place. In 2.1.3 a missing
or false value in the returned record becomes an empty string. The
helper clears the corresponding destinations when the identifier is
empty.

`switch_server_information` also starts with empty values for the old
instance-based `/moonraker/status`, `/moonraker/update` and
`/klipper/state` paths. The optional split-status branches still use
`klipper_state_prefix` followed by a slash and field name. The new
helper does not assign this prefix, and no later assignment was visible
in the module. With `publish_split_status` enabled, check the actual
topic on a broker before relying on the old prefix. The option still
defaults to false.

Both versions explicitly publish retained online presence on connect
and offline presence on a clean close. In 2.1.1, `component_init` and
`_do_reconnect` also registered a retained `{"server":"offline"}` last
will with `will_set` (lines 23335 and 14162 of `coroutines.c`). Both
calls and the named literal disappear in 2.1.3. This removes that
broker-side signal from this module on an abrupt connection loss.
How quickly another service or the app notices a lost printer remains
unverified.

## Missing job UID at startup

**Local printing needs no workaround for this error.** Both releases can log
`KeyError: 'uid'` in `MQTTClient._handle_started` during
`server:klippy_started`. The missing field identifies a print job.
Changing account credentials or the MQTT topic's `userId` cannot supply it.

### Why the lookup fails

The callback subscribes to all fields of `print_stats` and
`virtual_sdcard`. It copies `print_stats['state']` into
`self.job_state['jobState']`, then reads `print_stats['uid']`
unconditionally. The [routine index](../../analysis/firmware/2.1.3/mqtt-routines.csv)
identifies the corresponding coroutine body in each build.

| Firmware | Traceback in `mqtt.py` | Lookup and error path in `coroutines.c` |
| --- | --- | --- |
| 2.1.1 | Line 749 (`0x2ed`) | Lines 38813–38823 |
| 2.1.3 | Line 758 (`0x2f6`) | Lines 39889–39899 |

On 30 December 2026 the installed `mqtt.so` matched the reviewed 2.1.3
hash. Klipper's `klippy/extras/print_stats.py` matched its checkout
(`96ab906946ed`). Its `get_status()` omits `uid` in every print state.
The update supplies a separate `print_stats_manager.py` and
leaves `print_stats.py` in place. Moonraker accepts a UID for
[cloud print requests](FIRMWARE-2.1.1.md#cloud-print-requests), but
`start_print` passes only the filename to `SDCARD_PRINT_FILE`.

To check another printer, inspect the keys of `result.status.print_stats`
from `GET /printer/objects/query?print_stats`. The reviewed printer returned
`filename`, `filament_used`, `info`, `message`, `print_duration`, `state`
and `total_duration`. Requesting `?print_stats=state,uid` explicitly
returned `uid: null`. Klipper's `webhooks.py` lines 499–509 fill in
missing named fields with `None`. The all-fields subscription uses only
the keys Klipper actually supplies.

### What continues working

Moonraker registers `_status_update` before returning the initial snapshot
(`components/klippy_apis.py` lines 483–488). Its event dispatcher logs
individual callback exceptions and completes the event (`server.py`
lines 409–423). The subscription survives. Moonraker logged `Klippy ready`
after each of the nine tracebacks in the retained logs across both
versions. Local history recorded two completed prints after the earliest
occurrence. Both predated the 2.1.3 upgrade.

The exception skips the rest of this callback, including refreshing
`current_print_state`, restoring an active focus subscription and checking
whether to publish a summary. The initial `standby` default matches an
idle startup. After a Klipper reconnect, MQTT can retain a stale state
until another state update arrives. The effect on cloud job tracking
remains unverified.

### Where to fix it

The 2.1.3 constructor initializes the job UID to `native` and the print
state to `standby` (`decompiled.c` lines 74914–74915 and 75172–75174).
Later updates already use `.get('uid')` and replace the UID only when
the value is truthy (`coroutines.c` lines 42724–42777). State changes
can still trigger summaries for local jobs (lines 42896–42907 and
44652–44670).

A vendor fix in `_handle_started` could use
`self.job_state['uid'] = print_stats.get('uid') or 'native'` so startup
can finish. This would preserve a real job UID when present. It would
not recover a cloud identifier that never reached Klipper. No printer
configuration or firmware was changed to suppress this error.

## Reproduction

1. Follow the [USB extraction steps](FIRMWARE-2.1.3.md#inputs-and-reproduction).
   Copy each `home/mks/moonraker/moonraker/components/mqtt.so` to its
   own version directory under an ignored working directory. Check
   both hashes against [comparison.json](../../analysis/firmware/2.1.3/comparison.json).
2. For each module use the [2.1.1 headless invocation](../../analysis/firmware/2.1.1/README.md#reproduction)
   with the image pinned in [mqtt-diff.json](../../analysis/firmware/2.1.3/mqtt-diff.json).
   Use separate projects. Keep `decompiled.c`, `disassembly.txt` and
   `coroutines.c` beside the corresponding `mqtt.so`.
3. With `pyelftools==0.33` installed, run the
   [comparison tool](../../tools/Compare-QidiMqtt.py) from the repository
   root. The input directory contains `2.1.1/` and `2.1.3/`.

```console
python tools/Compare-QidiMqtt.py artifacts/vendor-firmware/2026-12-30/native/mqtt artifacts/mqtt-routines.csv
```

The tool checks module hashes and ELF addresses, decodes Cython wrapper
names and links each generator to its caller within that build. Serial
numbers shift across versions. The CSV gives one-based Ghidra symbol
lines and separate DWARF declaration lines in generated C. Add
`0x100000` to ELF virtual addresses for these Ghidra projects.

| Matched by name and role | 2.1.1 | 2.1.3 | Additions |
| --- | ---: | ---: | --- |
| Python wrappers | 87 | 89 | `_apply_report_topics`, `_handle_summary_timer` |
| Coroutine and generator bodies | 40 | 41 | `_handle_summary_timer` |
| Separate Cython implementations | 4 | 4 | None |

All 131 old entries have partners. To prioritise manual inspection,
`named_literal_refs` compares references to named Cython strings by
their ELF bytes. The referenced strings and counts match for 119 pairs.
Nine pairs change the set and three change only the counts. Matching
references alone cannot prove equivalent control flow or argument values.

Ghidra 12.1.2 recovered 102 of 103 selected named functions in 2.1.1 and
110 of 111 in 2.1.3, plus all 40 and 41 separately exported bodies.
The named pass includes compiler-generated helpers. Only the module
initializer `__pyx_pymod_exec_mqtt` timed out in both builds at 90 seconds
and again at 180 seconds with the [named exporter](../../tools/ghidra/ExportNamedDecompilation.java)
using the `normalize` simplification style. The client constructor
decompiled in both.

To check the 2.1.3 timer values independently, disassemble the initializer
with Capstone 5.0.9 in ARM64 mode. Resolve loads relative to
`__pyx_mstate_global_static` at ELF address `0x114570` using its DWARF
member offsets. At each recorded dictionary write, follow the key in
`x1` and the object in `x2` back to its integer or float construction.
The timeout and retry interval reuse the same 5.0 object. The index
records those addresses and selected pseudocode lines for manual checks.
Raw exports and vendor binaries remain local under `artifacts/`.
The [repository notice](../../NOTICE) covers derived evidence.
