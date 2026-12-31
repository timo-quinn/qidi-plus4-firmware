# Plus4 stock panel

[Plus4 Unofficial](../README.md) · [Widgets](status.py) · [Events](protocol.py) · [Bench preview](bench.py)

This bridge uses the installed TJC display and upstream Moonraker status.
It includes no TFT, vendor daemon or screen flasher. Status sessions are
read-only toward Klipper by default. An optional local endpoint accepts
the specific actions listed under [paired controls](#paired-controls-on-213).
The display still needs its existing panel firmware. Page assignments come
from host protocol analysis and need testing on each physical UI revision.
Keep the web interface available for actual control.

## Offline use

Run from the repository root or an extracted package's `recipe/` directory.
No serial library or network is needed for these commands.

```sh
python -m unofficial.screen startup --panel 2.1.1
python -m unofficial.screen check --panel 2.1.1 --host-ui 2.1.1
python -m unofficial.screen render snapshot.json --page 17
python -m unofficial.screen render printing.json --page 17 --panel 2.1.3
python -m unofficial.screen render paused.json --page 17 --panel 2.1.3
python -m unofficial.screen render snapshot.json --page 135 --box 1
python -m unofficial.screen replay panel.jsonl
```

`render` takes the status dictionary from a Moonraker object query or the
complete JSON response. A minimal synthetic `snapshot.json` is shown below.

```json
{
  "webhooks": {"state": "ready"},
  "extruder": {"temperature": 23.5, "target": 0},
  "heater_bed": {"temperature": 22.1, "target": 0},
  "display_status": {"progress": 0.42},
  "box_extras": {"boxes": [{"is_online": 1, "aht20_humidity": 39, "aht20_temp": 27}]}
}
```

Output lists one ASCII assignment and the corresponding framed hex per line.
Missing or invalid values are omitted except for the 2.1.3 print field resets
described below. A reported Klipper state other than
`ready` prevents rendering. The dryer's one-based Box number must be explicit.
Disconnected Box records take precedence over cached fallback telemetry.

| Page | Fields supported in the simulator |
| --- | --- |
| 3, main | Extruder, bed and chamber temperatures in `n0` through `n2` |
| 17, printing | Temperatures and targets, progress, elapsed time, flow and speed factors, speed in mm/s, sanitized basename, 2.1.3 tool labels, refill guidance, estimated time left, Z offset and layer counts |
| 35, control | Temperatures and targets, part cooling, auxiliary cooling and chamber circulation percentages |
| 99 and 100 | Bed and chamber readings |
| 135, Box drying | Relative humidity and temperature from a selected online Box through `plus4_box` and `aht10`, stock Box telemetry or older `aht20_f` data |

The sensor-only printer profile supplies hotend, bed and chamber measurements
without heater targets. Part cooling uses `fan_generic cooling_fan` or the
mainline `fan` object. Auxiliary and circulation use the matching `fan_generic`
objects. Older hosts can supply `output_pin fan0`, `fan2` and `fan3`.
Fan speeds round to the nearest whole percent.

For `replay`, supply one JSON object per line. `raw_hex` contains a complete
body **without** the three `ff` terminators, matching the repository's passive
capture format. `chunk_hex` contains part or all of a framed byte stream. This
example decodes a startup, a page report, a click and a numeric setting.

```json
{"raw_hex":"88"}
{"chunk_hex":"66 11 ff"}
{"chunk_hex":"ff ff 65 11 01 01 ff ff ff"}
{"raw_hex":"71 23 00 cd 00"}
```

Each `raw_hex` record stands alone. Finish any partial `chunk_hex` frame
before switching to `raw_hex`. Stream replay prefers a full-width page,
touch or setting packet when `ff` bytes could be either data or a terminator.
If the expected terminator is missing, an earlier one can mark a short
packet and preserve the next event. A partial frame at the end of a stream
is an error. Each frame may contain up to 4096 bytes including its terminator.

A click's `intent` is a diagnostic label. For example, page 17 widget 1 maps
to the pause/resume button and page 115 widget 3 to Box load. The decoder
does not act on a press or release. The Plus4 host treats `71` as a page,
widget and little-endian 16-bit value. In the example, the final setting
requests 205 °C for the nozzle. Keyboard contents and unknown payloads stay
out of decoded output. Keep captures and snapshots private.

## Startup and reconnect

The normal GLOBAL host startup sequence writes the host compatibility value
to `logo.version.val`, writes `1` to `logo.region.val` and selects page 3.
The 2.1.1 and 2.1.3 profiles send `0020101` and `0020103` respectively.
A pending TFT selects page 46 and first-run setup can select page 76.
The `startup` command **only simulates** the normal path. These values describe
what the host announces and cannot identify the firmware in the display.

A panel connected after the host has entered its refresh loop can miss these
initial writes. The stock 2.1.3 event handler logs a ready indication (`88`)
without repeating the startup sequence. A panel showing a startup error while
the host reports ready could be out of sync. UART counters, a host version
file and that banner alone cannot establish why. Check the current page and
a synchronized boot trace before inferring a firmware mismatch. The host
can start the TFT updater when a pending resource is present, so restarting
the stock service can have side effects.

On a reference printer updated to 2.1.3 with its display disconnected,
restarting the stock display daemon cleared the startup banner. The panel
then reported **UI version doesn't match firmware**. Reconnecting the UART
did not update the panel. This observation does not identify its exact
revision. The bridge never flashes a panel or overrides its version check.

Use `check` with the independently known panel and host UI versions. A
2.1.1 panel with a 2.1.3 host UI profile, for example, fails the check. A
successful check compares the declared profiles only. Neither the reader nor
the UART preview can discover the panel version from host metadata. If the
panel revision is uncertain or the display reports a mismatch, stay offline.

## Isolated bench preview and monitor

Use only on a Linux bench host with an independently identified 2.1.1 or
2.1.3 panel, a dedicated `/dev/ttyS1`, pyserial and local Moonraker. No other
process may be using the UART. Leave the panel on a supported page.
The bridge does not stop services. It checks that `makerbase-client` is
inactive and checks for the stock UI and updater. Before opening the port
and before each refresh, it checks for other open descriptors using the
UART's device number. It also requests an exclusive serial lock and sets
Linux `TIOCEXCL`. These checks cannot prevent all races with other processes.

Run in the bench host's PID namespace with an unfiltered `/proc` and access
to all processes' file descriptors. A restricted account may lack this
access even if it can open the serial port. The bridge refuses to proceed
when `hidepid` is enabled or descriptor access is denied.

```sh
python -m unofficial.screen preview --panel 2.1.3 --host-ui 2.1.3 --write-status
python -m unofficial.screen monitor --panel 2.1.3 --host-ui 2.1.3 --write-status --interval 1
```

Both commands require matching profiles before opening any connection.
`preview` refreshes once. `monitor` holds the same exclusive connection
and waits 1–10 seconds between batches, defaulting to one second. Stop
it with Ctrl+C or SIGTERM. Each batch requires all of the following.

- A fresh, read-only HTTP query to Moonraker on the same host and a ready
  Klipper state. The local monotonic clock must agree with the query
  timestamp. Repeated, out-of-order, future and two-second-old samples
  stop the monitor.
- A new `sendme` request at 115200 8N1 and exactly one current page reply.
  Both profiles support pages 3 and 17. Only 2.1.3 supports page 35.
- All three temperatures. The printing page also needs an active or paused
  job, progress and all configured heater targets. Both 2.1.3 pages 17
  and 35 support a passive chamber. The control page requires all
  installed heater targets and three fan speeds. A field that disappears after
  an earlier batch on the same page also stops the monitor, except for the
  specific printing page resets below.

Interrupted or unexpected serial traffic, including a touch, stops updates
and releases the port. Errors end the session without retries. A screen
may retain the last values after the session ends. Use Moonraker directly
to confirm current status. No startup, page change, heater, motor or Box
action is sent. These commands cannot clear a startup banner or recover
a disconnected screen. Bench behavior has been tested with synthetic HTTP
responses and simulated serial ports only.

## Manual changes on the 2.1.3 printing page

The [printer profile](../printer/README.md) supplies a passive
`temperature_sensor chamber_probe` unless chamber heating is enabled.
With a valid probe reading and no `heater_generic chamber`, page 17 shows
the measured temperature in `n2` and clears the chamber target with
`t10.txt=""`. Page 35 has a numeric target, so the same profile writes
`n5.val=0` to clear any previous setting. A configured chamber heater
still needs a valid target. Missing or malformed heater data cannot
stand in for a passive probe.
The hotend and bed always need targets for bench printing updates.

On 2.1.3 `t1` first uses the checked job's `slicer_remaining_minutes`.
For example, `M73 P60 R75` shows `1h15m` and 60%. Without a valid slicer
estimate, the bridge estimates time remaining from elapsed print
time and `display_status.progress` once progress reaches 1%. A tilde marks
the estimate. It assumes a constant rate. Klipper may base progress on
file position, so changing layer times and pauses can make the estimate
inaccurate. The bridge blanks the field when it lacks usable inputs.
`t4` displays `gcode_move.homing_origin` Z in millimetres to three decimal
places or clears the field when that value is unavailable. This is a
readout only.

Klipper resets both `print_stats.info.current_layer` and `total_layer`
to `null` when selecting a new file without layer counts. For this pair
the bridge resets the numeric layer counter to zero and blanks the total.
Zero with a blank total means no layer data. A monitor or session also
blanks previously displayed elapsed time and flow percentage if the values
disappear or become `null`. A partial layer update or a malformed reading
cannot substitute for a previously displayed value.

On confirmed page 17, a mapped SD print can show `T0 Box 1A - cube.gcode`
in the filename field (`t5`). The complete title fits within 48 ASCII
characters by truncating the sanitized basename. The label requires
a ready host, `print_stats.state` equal to `printing`, an active
`virtual_sdcard`, no pause or pending M600 or tool change, and a
`plus4_tools.active_tool` mapped to the armed, unlatched Box guard slot.
The label identifies the operator-confirmed lane. It does not measure
the material in the nozzle. The 2.1.1 profile and offline renders without
`--panel 2.1.3` keep the filename alone.

The title can preview the next change, for example
`T0 Box 1A - Next T1 Box 4D - cube.gcode`. An explicit manual change
appears as `Next M600`, including on printers without a Box. These labels
come from the [checked SD file](../printer/README.md#progress-during-playback).
A forecast is informational. Wait for the actual pause.

When the checked job still needs a tool on a confirmed empty lane, the
title prioritizes the first upcoming empty lane, for example
`T1 Box 4D - Box 1B empty (T2 needed later)`. This keeps
the current tool visible. A refill warning is advisory. Check the job
state before handling spools. The title returns to the filename after
the warning clears.

During a manual intervention, a short prompt replaces the title.
It requires a ready host, `print_stats.state` equal to `paused`,
`pause_resume.is_paused` true and `virtual_sdcard.is_active` false
in the same query.

| Example prompt | What the host reported |
| --- | --- |
| `M600 - Change filament` | A manual change is pending without a requested tool. |
| `Check printer filament` | The enabled printer switch reports no filament. This also works without a Box. |
| `Check Box 1A motion` | The guard latched a motion stall on the formerly armed lane, slot0. Check the filament path and encoder. |
| `Check Box motion` | The guard reports a stall but the lost lane cannot be verified. |
| `Check Box runout` | The guard is latched without a more specific confirmed warning. |
| `Wait for pause - T1 Box 4D` | SD has stopped but the printer has yet to report idle. |
| `Refill T1 - Box 4D` | The requested lane reports empty after preflight. |
| `Check Box 1A path - Next T1 Box 4D` | No release of the old Box path has been observed. |
| `Load T1 - Box 4D` | The old path cleared. The requested lane has a spool. |
| `Check filament - T1 Box 4D` | The new path is occupied but the printer switch is empty. |
| `Wait for sensors - T1 Box 4D` | A change in sensor readings restarts the two-second wait. |
| `Verify T1 Box 4D - Arm slot15` | Verify the physical path and material before manually confirming the requested slot. The print stays paused. |
| `Check T1 - Box 4D` | The stage is uncertain or the observed inputs disagree. |
| `T1 - Check resume` | The requested lane is armed. Verify the printer and clearances before considering resume. |

Alpha.15 hosts report a [transfer stage](../box/README.md#supervised-slicer-tool-changes).
The panel cross-checks the requested lane, printer switch and Box paths
before showing the arm or resume prompt. Earlier hosts retain the simpler
load, refill and check prompts. On those hosts `Load` can appear while
the old path remains occupied.

The bridge uses `filament_switch_sensor filament` only when `enabled`
and `filament_detected` are booleans. A guard reason of `filament` alone
cannot distinguish an empty switch from a disabled one. A verified tool
request keeps its lane visible during replacement. Otherwise a confirmed
empty printer switch takes priority over a Box warning or standalone M600.

Only a latched `motion_stall` with no armed slot identifies an encoder
stall. If supplied, the motion monitor must be inactive and its recorded
advance must reach the configured distance. The bridge never infers a
stall from an idle encoder. A displayed lane comes from `lost_slot` and
must agree with any tool mapping. Verify the path, recover the guard and
check the live readings before resuming. Re-arming clears the stall prompt.

Tool prompts require a pending `gcode_macro M600` change, a matching
`plus4_tools` request and one-to-one mapping, and consistent Box guard
state. Only T0–T15 and slot0–slot15 are accepted. The bridge generates
the text locally. It never displays raw status messages, filament labels
or guard reasons. The prompt cannot arm a guard, move filament or resume
printing. Use the [Box controls](../box/README.md) and
[printer controls](../printer/README.md) for supervised intervention.

On every confirmed refresh the bridge recomputes the title. When neither
label nor prompt applies it restores the sanitized basename, or clears
the title if the name is unavailable.
If the job ends, the paused job changes or required fields disappear,
a running monitor or session clears its previous label or prompt before stopping
only when the status is fresh and the panel still confirms page 17.
Loss of communication, a one-shot preview or an interrupted batch can
leave old text visible. Check Moonraker for the current state.

## Follow a panel through a restart

[Session mode](session.py) adds event handling to the status display. It uses
the same serial ownership, profile, freshness and page checks as `monitor`.
To rehearse a session offline, save these synthetic cycles as `cycles.jsonl`.

```json
{"events_hex":"88 ff ff ff","now":1.1,"result":{"eventtime":1,"status":{"webhooks":{"state":"ready"},"extruder":{"temperature":23},"heater_bed":{"temperature":22},"heater_generic chamber":{"temperature":21}}},"reply_hex":"66 03 ff ff ff"}
{"events_hex":"86 ff ff ff"}
{"events_hex":"87 ff ff ff","now":5.1,"result":{"eventtime":5,"status":{"webhooks":{"state":"ready"},"extruder":{"temperature":24},"heater_bed":{"temperature":22},"heater_generic chamber":{"temperature":21}}},"reply_hex":"66 03 ff ff ff"}
```

```sh
python -m unofficial.screen session --panel 2.1.3 --host-ui 2.1.3 --trace cycles.jsonl
```

Each line represents one poll. Optional `events_hex` holds framed notifications
already waiting at the start of the poll. For an awake panel, provide the
Moonraker query `result`, observation time `now` on the same monotonic clock
and the bytes returned after `sendme` in `reply_hex`. The example refreshes
three main-page temperatures, sleeps without a query and refreshes again
after waking. Replay prints event kinds, sleep state, confirmed page,
property count and the one-based Box number for a completed climate update.
An interrupted batch has no completed page and reports zero
even if a few properties were already written.

To use the same logic with an isolated bench panel, replace `--trace cycles.jsonl`
with `--write-status`. The options are mutually exclusive. The live interval
defaults to one second and accepts `--interval` from 1 to 10 seconds.

- Ready (`88`) and wake (`87`) discard the previous page. Sleep (`86`)
  suspends queries and writes until ready or wake.
- In a status-only session, a mapped touch (`65`, type 0 or 1) on the last
  confirmed page cannot control the printer. The Box tabs select telemetry for display only.
  Local navigation takes effect only when the panel confirms its new page.
  A notification during a query or refresh interrupts it. The next awake
  poll fetches a fresh local snapshot and queries the current page again.
- Unknown input, unsolicited page reports, unsupported pages, malformed
  frames and bursts of more than eight events per poll end the session.
  The bridge never forwards raw touch or keyboard data. It cannot
  force the panel past a startup banner, update page or version mismatch.

### GLOBAL startup on ready

The 2.1.3 session can initialize a confirmed GLOBAL display with
`--initialize-on-ready`. Rehearse it with `--trace` before considering a
dedicated panel. This option is independent of the Klipper control socket.
Only a single fresh `88 ff ff ff` notification starts the sequence. The
printer must be ready and idle with all three temperatures, idle
`print_stats`, inactive virtual SD and a confirmed unpaused state.
The bridge sends the three fixed GLOBAL frames and requires a fresh
page 3 reply before writing status. Replay reports `initialized`.

Neither waking nor connecting triggers initialization. Stop on a version
mismatch or unexpected page. This mode cannot identify a display,
install a UI resource or recover a failed update.

### Paired controls on 2.1.3

The optional [Klipper endpoint](plus4_panel.py) and [screen client](actions.py)
support the actions below. Both require explicit activation. A normal session
never opens a Klipper socket. The stock host lacks this endpoint.

| Page | Input | Result |
| --- | --- | --- |
| 3 or 17 | Case light, widget 0 or 5 respectively | Set the opposite of the confirmed binary state. Klipper rechecks that state before writing. |
| 3 or 35 | Control widget 34 or home widget 33 | Open the idle control page or return to the print or main page. |
| 17 then 53 | Cancel widget 0, then confirm widget 0 | Cancel the same active or paused SD job. Widget 1 on page 53 returns without cancelling. |
| 17 | Pause/resume, widget 1 | Pause an active virtual SD print. A paused job stays paused. Resume still needs the printer controls and any required filament confirmation. |
| 17 | Flow setting 2, speed setting 3 | Apply 90–100% flow or 50–100% speed on the same active, checked SD job. Both ends reject a pending filament change or latched guard. |
| 35 | Numeric settings 0, 1, 2 | Set a positive hotend, bed or installed chamber heater target to zero while idle. All nonzero requests are ignored. |
| 35 | Numeric settings 22, 23, 24 | Set part, auxiliary or chamber circulation fan to 0–100% while idle with heater targets off. |

Rehearse with `session --panel 2.1.3 --host-ui 2.1.3 --trace cycles.jsonl
--rehearse-controls`. Replay reports the proposed action and opens no
socket. Use consecutive samples containing the same `plus4_panel` status
from the independent host and the same confirmed page. The case light
also requires `output_pin caselight`. A touch uses type 1, ignoring a
matching type 0 release. The physical edge convention needs bench testing.

On an isolated development host only, stage a calibrated stack using
`prepare --operations --panel-controls`. Pair its `[plus4_panel]` endpoint
by supplying the absolute `--controls-socket` path to the same Klippy
instance in a `session --write-status` invocation. Use a 1–1.5 second
interval. Keep the socket private. The per-process identifier prevents
accidental cross-printer requests and is visible in status. It provides
no authentication.

With controls enabled the bridge can follow a checked SD job from
home to page 17. After completion or cancellation it returns from page
17 or 53 to home. These transitions require consecutive samples from
the same paired process, a change of job identity, no competing input,
a confirmed source page and a new destination reply. Replay supplies
the second reply as `navigation_hex`. Neither transition sends Klipper
an action. Status-only sessions never initiate these changes.

A cancel touch on page 17 never stops the printer by itself. If the
panel still reports page 17, the paired client sends `page 53` and
queries it again. Only a fresh page 53 confirmation opens the ten-second
window for the separate confirmation touch. A gap over two seconds,
unrelated input, page change or changed job or process invalidates it.
The dialog receives no property writes. The endpoint rechecks the SD
state under the G-code mutex and uses `CANCEL_PRINT`. This is ordinary
job cancellation. It can wait for a running command to finish.

In paired replay, `reply_hex` is the first page response. If the bridge
requests a page change, supply a second `navigation_hex` in the same
cycle. For example, after confirming page 17, supply `65 11 00 01 ff ff ff`
as `events_hex`, `66 11 ff ff ff` as `reply_hex` and `66 35 ff ff ff` as
`navigation_hex`. On the next cycle, confirm with `65 35 00 01 ff ff ff`
and another `66 35 ff ff ff` page reply. The two page numbers are
hexadecimal. Replay opens no socket.

The client drops ambiguous gestures and debounces settings for two seconds.
Pause stays available immediately after a setting change. A fresh sample
must still identify the same active job.
The endpoint checks the process, job, state and sample age under the
G-code mutex. Expired requests, a rejected action or lost acknowledgement
stop the client without retrying. Check the resulting state separately.
The panel cannot start heating, home axes, extrude, resume, cut
or drive any Box motor. Page 35 fan controls also work with a passive chamber
when the probe has a valid reading and both other targets are zero.

### Temperature and Box pages on 2.1.3

Only the 2.1.3 `session` uses these additional pages for bench writes.
Pages 99 and 100 require both bed and chamber temperatures from the
heaters or diagnostic probes. They show whole degrees in `t11` and `t13`.
The independent Box profile needs `--environment` for page 135.

1. Open page 135 on the isolated panel. The first page confirmation
   (`66 87 ff ff ff`) sends no fields, even for a single Box.
2. Tap the desired Box tab. For example, `65 87 01 01 ff ff ff` selects
   Box 2. The session requires consecutive online independent Boxes
   starting at Box 1 and a stable count while this page is open.
3. After a fresh Moonraker query and another page 135 confirmation,
   `t0` shows relative humidity and `t1` shows temperature, both from
   `aht10 box2` in this example. A missing or invalid field or the
   sensor's zero/zero reset value blocks both writes.

Leaving the page, ready, sleep, wake, a nonselection touch or an
interrupted refresh clears the selection. Tap again after the page is
confirmed. Conflicting touches, missing Boxes or mixed stock and
independent hosts end the session. The two assignments are separate UART
writes. An interruption can leave old or partial values visible until
the next complete refresh. The bridge does not draw a tab highlight,
set targets or start or stop drying. Check the selected Box and readings
in Moonraker before relying on the display.

## Protocol evidence

The [2.1.3 comparison](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md) documents
the local export format. These line ranges refer to that USB host export.

| Evidence | Relevant routines or export lines |
| --- | --- |
| Boot, UART and pending TFT handling | `main` lines 221–240 and 430–509, `mks_get_version` 44192–44237 |
| Page routing | `refresh_page_show` dispatch at ELF `0x60fd50`, indexed from page 3, with table at `0x8b5e14` |
| Main, print and control fields | `refresh_page_main` 39542–40011, `refresh_page_printing` 37607–38780 and `refresh_page_control` 35906–37584 |
| Printing fields | Lines 37933–37941 and 37972–37979 send elapsed time and flow to text fields `t0` and `t2`. Lines 38314–38335 send the current layer to numeric `n4` and the total to text `t6`. The reset behavior is independent. |
| Print time and Z | Lines 37948–37954 use `t1` for calculated time. Lines 37887–37892 and 37989–37993 link Z from the homing origin to `t4`. The estimate and rounding here are independent. |
| Cancel dialog | Lines 157827–157833 open page 53 from print widget 0. Lines 159160–159169 distinguish confirmation from return. |
| Printing title | `refresh_page_printing` 38302–38313 sends the basename to `t5`. The tool labels and manual change prompts are independent uses of that text field. |
| Bed and chamber | Pages 99 and 100 call `show_temperature` at ELF `0x610390` and `0x610398`. Lines 55320–55336 map `t11` and `t13`. Lines 77762–77771 and 73769–73777 tie the second field to the chamber. |
| Box climate | Page 135 calls `RefreshBoxDrying` at ELF `0x610420`. Lines 85357–85360 and 96065–96088 map `t0` and `t1` to humidity and temperature. |
| Box tabs | Lines 162028–162041 map widgets 0–3 to Box indexes 0–3. `SetSelectedBoxIndex` lines 94765–94774 checks the index against the count. |
| Framing | `send_cmd_txt` 155807–155835 and `send_cmd_val` 155985–156009 reference `ff ff ff` at ELF `0x8f6a88`. The framed `sendme` is at `0x8f6b00`. |
| Input | `parse_cmd_msg_from_tjc_screen` 156878–157066, click handler 157114–162539 and setting handler 162544–162723 |

The 2.1.1 export also maps main and print to pages 3 and 17, and contains
the same framing and page query. The [Nextion instruction set](https://nextion.ca/nis/)
describes `sendme`, the `66` reply and `88` ready indication. The stock
host reads arbitrary UART chunks. A real trace still needs to confirm the
inbound frame boundaries on each panel revision.
