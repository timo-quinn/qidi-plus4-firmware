# X-7 V1.0 host profiles

[Plus4 Unofficial](../README.md) · [Renderer](profile.py) · [Status fields](status.py)

**Offline development only. Do not install these files or flash a controller.**
These profiles have synthetic tests. The new board firmware, sensor polarity,
driver settings, thermal behavior and motion have not been commissioned on
a physical printer.

## Inspect a profile

Run these commands from the repository root or the extracted `recipe/`.
Use a new directory each time. Rendering and verification use the Python
standard library and never open a device, send G-code or install files.

```sh
python -m unofficial.printer render --out artifacts/plus4-inputs
python -m unofficial.printer verify --out artifacts/plus4-inputs
```

The default diagnostic profile uses `kinematics: none`. It describes the two
MCU links, MAX6675, bed, chamber and independent chamber guard thermistors,
host and MCU temperatures, filament switch and both stock probe inputs.
It defines no steppers, heaters, fans or print macros. With `--probe beacon`,
it omits the stock probe inputs. It leaves the external Beacon disconnected
at this stage. This is a sensor profile. The separate two-UART
[smoke test](../configs/smoke-test-printer.cfg) declares no sensor pins.

`verify` regenerates expected files from `profile.json`, then compares the
directory contents byte for byte. It rejects extra files, links and edits.
It checks an unmodified render only. It cannot establish hardware identity,
approve calibration, authenticate the supplied measurements or verify a live
`SAVE_CONFIG` block. The output may contain a unique Beacon serial. Keep
rendered files outside Git.

## Review the commissioning profile

`--stage commission` adds active hardware declarations for bench review.
It produces `printer.cfg`, `profile.json` and a separate `operations.cfg`.
The print layer is commented out. The renderer puts calibratable settings
directly in `printer.cfg` so they can be changed on a commissioned machine.

Use measured offsets in millimeters. The following shell examples assume
you have supplied those measurements and the device path locally.

```sh
python -m unofficial.printer render --stage commission --probe stock \
  --x-offset "$PROBE_X" --y-offset "$PROBE_Y" --z-offset "$PROBE_Z" \
  --part-fan stock --out artifacts/plus4-stock

python -m unofficial.printer render --stage commission --probe beacon \
  --beacon-serial "$BEACON_BY_ID" --x-offset "$BEACON_X" --y-offset "$BEACON_Y" \
  --part-fan pb4 --out artifacts/plus4-beacon
```

| Option | Effect |
| --- | --- |
| `--probe stock` | Use upstream `[probe]` on toolhead `!PA10` and centered safe Z homing. The mainboard `U_1:PC1` contact input is a diagnostic button only. The measured primary Z offset must be positive and below the 5 mm horizontal travel clearance. |
| `--probe beacon` | Require a stable Beacon by-id path and measured XY offsets. Use proximity homing with automatic contact calibration off. A compatible probe and locally calibrated model are required. |
| `--beacon-axes=MAP` | Use the Rev H accelerometer for resonance testing. Supply the measured orientation as three distinct, comma-separated axes with optional minus signs. This excludes `--adxl345`. |
| `--part-fan stock` | Use toolhead PA8 with PA9 tachometer. Toolhead PB4 drives the third hotend fan. |
| `--part-fan pb4` | Use the two-wire PB4 blower in place of the stock part fan. No tachometer or second owner for PB4. The mainboard `U_1:PB4` stays assigned to the X motor in both layouts. |
| `--adxl345` | Include the stock toolhead SPI accelerometer and resonance tester. No frequency sweep runs automatically. |
| `--hall-raw A B` | Supply local Hall sensor readings for 1.50 and 2.00 mm gauges. The width sensor and flow correction start disabled. |
| `--chamber` | Replace passive PA1 temperature reporting with the PC8 chamber heater and its dedicated fan. Keep PC2 as an independent sensor. Chamber heating stays opt-in, with a 0.4 power cap. |
| `--calibration FILE` | Add measured PID gains or input shaping to a commissioning profile. See [local measurements](#local-measurements). |

The reviewed [hardware map](hardware.cfg) uses the STM32F103 toolhead as
`mcu` on UART2 and the STM32F401 mainboard as `U_1` on UART0, both at
500000 baud. This naming follows the motion profile. The UART-only smoke
test names the same links differently. The profile uses CoreXY, two TMC2240
XY drivers, three TMC2209 drivers for independent Z motors and extrusion,
sensorless XY endstops, an independent runout switch, CPU cooling, case light
and beeper. It limits XY travel to 305 mm on the positive side. The renderer
recomputes screw and tilt positions for the probe mount and clips the mesh
to reachable points.

The hardware map adapts this project's reviewed mainline X-7 configuration.
Wiring choices follow the factory and modified toolhead layouts. The base
profile includes no measured heater PID gains, Hall readings, input shaper
values, Beacon models, meshes or machine identifiers.

## Capture a Beacon configuration

Use [capture](capture.py) to compare an X-7 Beacon proximity configuration
with the renderer. It reads `webhooks.state` and `configfile.config,settings` from
a trusted Moonraker or a private JSON query response. The first example
performs a read-only comparison. The second generates a new local profile
for offline review. Keep both the input and output private.

```sh
python -m unofficial.printer capture --url "$MOONRAKER_ORIGIN"
python -m unofficial.printer capture --snapshot "$QUERY_JSON" \
  --chamber --include-model --out artifacts/measured-printer
python -m unofficial.printer verify --out artifacts/measured-printer
```

Check the physical board version before relying on a comparison. The
matcher checks the declared UART paths, pins, selected drive geometry,
fan layout and probe method. For stock Boxes it compares the four lanes,
indicator and fan pins, thermistors, I²C bus and reader selects per Box,
plus the first shared path and encoder pins. It reports the count without
carrying over vendor device IDs. Configure independent Boxes separately.
Unknown wiring requires review. The comparison cannot test actual wiring,
sensor polarity or electronics.

Capture retains the binary case light startup value on the checked PC7 pin.
It also carries over the configured TMC2209 sense resistance for both Z
drivers and the extruder. Include the resolved Moonraker settings when
the raw file omits it. All three must agree at 0.110 or 0.075 ohm.
Manual renders retain the X-7 template value of 0.075 ohm. Verify the
driver configuration before motion on a different board.

Capture validates any ADXL345 wiring, then omits the accelerometer and
resonance tester. The retained toolhead requires a clock field absent from
the pinned host's query. Saved input shaping still applies. Use manual
rendering with `--adxl345` only on a compatible controller.

The output includes the Beacon device and offsets, heater gains, supported
axis shaping and Hall calibration when present. The profile retains the
independent limits and omits stock macros, mesh, service configuration and
automatic insertion. Chamber heating and the saved default Beacon model
each require their own flag. Only reuse a model on the same probe, mount,
nozzle and plate after checking calibration. A successful import does not
establish clearance or calibration quality.

## Local measurements

Supply a private JSON file with measurements from the specific machine and
hardware configuration under review. The renderer accepts a nonempty object
with any of the following sections. The Python API accepts the same object
as `render(..., calibration=measurements)`.

| JSON section | Measurements |
| --- | --- |
| `extruder`, `heater_bed`, `heater_generic chamber` | Each supplied heater needs all three numeric fields `pid_kp`, `pid_ki` and `pid_kd`. The chamber also requires `--chamber`. |
| `input_shaper` | Supply `shaper_type_x` and `shaper_freq_x` for X or the corresponding `_y` keys for Y. Both axes may be supplied. Each measured axis also accepts an optional `damping_ratio_x` or `damping_ratio_y`. |

For example, this synthetic file exercises only the X-axis parser.

```json
{"input_shaper": {"shaper_type_x": "mzv", "shaper_freq_x": 42.5}}
```

Use your local file to generate a fresh review directory.

```sh
python -m unofficial.printer render --stage commission --probe stock \
  --x-offset "$PROBE_X" --y-offset "$PROBE_Y" --z-offset "$PROBE_Z" \
  --part-fan stock --calibration "$MEASUREMENTS_JSON" --out artifacts/plus4-measured
python -m unofficial.printer verify --out artifacts/plus4-measured
```

The renderer accepts PID coefficients from 0.001 to 1,000,000 and shaper
frequencies from 5 to 200 Hz. Only the chamber may also use exactly
zero for `pid_kd` when the measured controller is PI. These input limits cannot establish that a
measurement is appropriate for the hardware. Damping ratios must be
nonnegative. The [pinned Klipper definitions](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/shaper_defs.py#L146-L159)
limit them to 0.99 for `zv`, `mzv` and `zvd`, 0.4 for `ei`, 0.3 for
`2hump_ei` and 0.2 for `3hump_ei`. Omitting damping leaves Klipper's
default in effect. Duplicate or unknown fields and incomplete measurements
are rejected before creating the output directory.

Only supplied heaters switch to PID. Others keep `watermark` control.
Unmeasured axes have no shaping configured. The print layer stays disabled
and the chamber guard, verification settings and power limits remain in
place. Verification uses the measurements recorded in `profile.json` and
does not need the original file. Keep both files outside Git.

## Beacon host integration

The [pinned Beacon host module](https://github.com/beacon3d/beacon_klipper/blob/7c71e984abfa889721b36409989ed34067d40240/beacon.py)
requires NumPy. It can run without its updater, in which case it omits the
probe firmware version check. It still expects a compatible Beacon MCU
and sensor firmware. The rendered mesh has no faulty-region interpolation,
so it does not require SciPy for that feature.

The optional `beacon model default` calibration object binds `serial`
to the selected USB device. It requires ten finite `model_coef` values,
ordered pairs for `model_domain` and `model_range`, and numeric
`model_temp` and `model_offset` fields. The renderer checks the 2 mm
trigger and samples the normalized polynomial for reversals. This
screens out malformed fits but cannot verify probe performance.

Beacon takes the physical bed center for proximity homing and applies its
own XY offsets. Stock `safe_z_home` takes an already offset nozzle position.
Beacon homes Y before X and checks for a loaded model before probing Z.
The X-7 Beacon profile reduces Y to 80% and X to 60% of each configured
run current for sensorless homing. Each requested axis settles for two
seconds, homes, then moves to its absolute 20 mm coordinate at 50 mm/s.
After the move completes the hook restores the configured current and
the caller's positioning mode and feed rate. After interrupted homing,
check driver currents and axis state before further movement.
The pre-Z check runs **after** the initial hop and any requested XY homing.
It cannot prevent that motion. Clearance around the chute, StallGuard tuning
and move-away behavior still require separate checks on each machine. This
profile does not inherit motor-current or move-away macros. See the
[Beacon commissioning guide](https://beacon3d.com/quickstart/).

## Print layer and verification limits

Before enabling printing in any future bench build, independently confirm
the board revision, fan connectors, sensor and heater assignments, driver
currents and directions, travel, endstops, Z reference and thermal protection.
Use the [Klipper checks](https://www.klipper3d.org/Config_checks.html) and
[probe calibration guide](https://www.klipper3d.org/Probe_Calibrate.html)
when planning hardware validation. The stock two-sensor offset routine,
reverse Z homing, cutter, chute and brush travel remain unverified and are
omitted. Neither a successful render nor a `ready` state authorizes a print.

- Klipper's default heater verification settings remain in force for all
  channels. The slower chamber may trip the default rate check. File-output
  simulation cannot validate thermal behavior. The power cap cannot establish
  whether a heater, relay or wiring is electrically safe.
- A nonzero `M141` request requires PID calibration, all axes homed and Z
  below 270 mm. The [optional chamber guard](chamber.cfg) also checks every
  two seconds and clears a positive target if clearance is lost. A busy
  G-code queue can delay that check. It does not reproduce the vendor's
  coupled bed heating policy or act as a hardware cutoff.
- [Controls](controls.cfg) map P0, P2 and P3 to part, auxiliary and circulation
  cooling. Cancellation and idle timeout use `PLUS_FOUR_STOP` to turn off
  the heaters, those fans and the beeper. They send no park, retract or
  motor-release commands. The previous name `PLUS4_STOP` splits at the
  embedded digit in the [Klipper command parser](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/gcode.py#L201-L216).
  Regenerate old profiles before comparing them with this revision.
  Hotend and chamber heater fans remain under dedicated thermal control.
- [Operations](operations.cfg) adds virtual SD, object exclusion, arcs and
  slicer entry points. `PRINT_START` requires homed axes, a completed Z tilt,
  a loaded mesh, filament when the switch is enabled, valid requested targets
  and local PID calibration. It expects `BED`, `HOTEND` and optional `CHAMBER`
  or `BED_TEMP`, `EXTRUDER_TEMP` and optional `CHAMBER_TEMP`. It performs no
  automatic homing, leveling, purge or tool change. Re-homing after tramming
  and correct mesh selection remain operator responsibilities.
- Native pause preserves the G-code state. The operations layer accepts
  `RESUME` only for paused virtual SD jobs. It checks homing, filament
  and hotend readiness before invoking Klipper's original resume. End aliases
  `PRINT_END` and `END_PRINT` finish queued motion, stop heating and clear
  the mesh. The macros are convenience checks. Direct commands bypass them.
- `unofficial.printer.assess(status)` accepts Moonraker object status from
  a complete query. It handles both stock and mainline names. `ready`
  means the host reports ready and core telemetry is present without a
  reported error. The result excludes file names, raw messages, serials
  and configuration. It compares MCU family, clock, baud rate and UART pins
  with the X-7 wiring. A mismatch produces a warning. Missing constants
  appear as `null`. When available, the report includes Beacon coil temperature
  and whether a model is loaded. It does not assess model quality, print
  safety or sensor accuracy.

## Manual filament change

The optional operations layer supports a bare `M600` in a virtual SD
print on either probe profile. Use the standalone command without slicer
arguments. A trailing semicolon comment is accepted. Extra parameters
raise a command error and can cancel the virtual SD job.

1. `M600` records a pending change, invokes Klipper's native `PAUSE` and
   displays a host message. The macro leaves heater targets unchanged.
   It adds no parking move, extrusion, retraction, cutting or Box action.
2. Wait for both Klipper's pause flag and the virtual SD print's `paused`
   state. The `gcode_macro M600` object exposes `pending`. The printer
   status report calls it `filament_change_pending` and reports `null`
   if the object or flag is unavailable.
3. After the manual change, check the path back to the saved position.
   Klipper's [native resume](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/pause_resume.py#L59-L86)
   can move the toolhead back to that position. Resume this change only
   with `RESUME CONFIRM=FILAMENT_CHANGED`. The switch must be enabled and
   report filament, all axes must be homed, and the hotend must allow
   extrusion with a target inside its configured extrusion range.

The confirmation applies to one request. A failed check retains the
pending change and requires a new confirmation. Plain `RESUME` remains
available for ordinary virtual SD pauses. While a change is pending,
the macros refuse `M23`, `M24`, `M26`, `CLEAR_PAUSE`, `SDCARD_RESET_FILE`,
`SDCARD_PRINT_FILE` and a new `PRINT_START`. Cancellation, print end,
`PLUS_FOUR_STOP` or the idle timeout
cancel a pending change and its job. The 1,800-second idle timeout
depends on Klipper's idle detection and is not a separate pause timer.

When the optional [Box guard](../box/README.md) is present, a latched
runout fault also blocks `PRINT_START` and `RESUME`. Both commands
recheck the guard before heating or resuming. The SD entry points
`M24` and `SDCARD_PRINT_FILE` request the same check. Resolve a latched fault
using the guard's recovery procedure or cancel the job. A filament change
never arms, selects or feeds a Box lane. These checks are macro-level
controls. Direct access to renamed commands or macro variables bypasses
them.

## Supervised slicer tools

For a [combined stack](../README.md) with `--operations`, `--runout-guard`
and `--tools`, the [Box tool handler](../box/plus4_tools.py) accepts bare
`T0` through `T15` in virtual SD jobs. Each tool must map to a distinct
configured lane. Arm the manually loaded lane before starting. A request
for that lane continues immediately. A request for another available
lane enters the same manual `M600` pause described above.

The status report includes `pending_tool` and `pending_slot` as a pair,
for example `T1` and `slot15`. Missing or invalid pairs appear as two
`null` values. Check the requested spool, release the previous filament
path and manually load the requested lane. Follow the [Box recovery
procedure](../box/README.md) to re-arm the guard before confirming the
change. The resume macro checks the guard and the tool request immediately
before restoring the native pause state. The request clears after that
restore or after job cancellation. No macro moves filament between lanes.

## Inspect a job offline

Use the same stack directory used for the intended configuration. This
command reads the local files without submitting or executing the job.

```sh
python -m unofficial check-job --stack "$STACK_DIR" --gcode "$JOB_FILE"
```

The [inspector](job.py) checks tool syntax, mapped lanes, heater targets
and fan requests against the verified stack. An operations profile without
a tool map accepts manual `M600` changes but cannot resolve any `T` command.
Keep extruder setup outside slicer files. The inspector rejects
`SYNC_EXTRUDER_MOTION` and `SET_EXTRUDER_ROTATION_DISTANCE` because they
can disconnect the stepper or alter the calibrated extrusion distance.
It also rejects `SET_FILAMENT_SENSOR` so slicer commands cannot silently
disable the switch. Supply plain UTF-8 text without a byte order mark,
numbered lines or checksums. End every command
with LF or CRLF. The CLI limits each line to 64 KiB. The pinned
[virtual SD reader](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/virtual_sdcard.py#L254-L273)
dispatches complete lines only.

- `initial_tool` and `initial_slot` describe the first syntactically valid
  tool command. They cannot establish which spool is loaded.
- `tool_counts` includes repeated and unmapped requests. `m600_count`
  counts explicit `M600` lines only. The actual number of pauses depends
  on the currently armed lane.
- `tool_last_byte` gives the UTF-8 byte offset immediately after each
  tool's final command, including the line ending. The scanner retains
  one offset per tool even when the sequence preview is truncated.
- `sequence` and `issues` show up to 64 entries each with one-based line
  numbers. Counts cover the full file. Truncation flags indicate omitted
  details. The report excludes filenames, raw commands and comments.
- Exit code 1 indicates detected issues, including unsupported
  [stock Box commands](../../docs/integrations/AMS-COMPATIBILITY.md#registered-g-code-api),
  common automatic filament commands and manual-only controls. Exit
  code 2 indicates a file, stack or invocation error.

For a mapped stack, append `--snapshot "$QUERY_JSON"` to compare the job
with a saved Moonraker query. The optional `supply` report checks the idle
printer, guard, configured paths and filament switches. A snapshot only
describes the instant it was taken. The native check always runs again.

### Heater and fan requests

Both the offline inspector and the virtual SD start commands apply the following
checks to explicit lines in a job. Temperature values are in °C. Limits
come from [hardware.cfg](hardware.cfg), [operations.cfg](operations.cfg)
and [controls.cfg](controls.cfg).

| Request | Accepted parameters |
| --- | --- |
| `PRINT_START` | One `BED` or `BED_TEMP` from 0 to below 125 and one `HOTEND` or `EXTRUDER_TEMP` from 175 to below 370. Optional `CHAMBER` or `CHAMBER_TEMP` follows the chamber limit below. |
| `M104`, `M109` | `S` from 0 through 370. Optional `T0` addresses the only physical extruder. |
| `M140`, `M190` | `S` from 0 through 125. |
| `M141`, `M191` | `S` from 0 through 65 with a chamber heater. Only zero is accepted without one. |
| `SET_HEATER_TEMPERATURE` | `HEATER=extruder` or `HEATER=heater_bed` with explicit `TARGET` in the respective direct range. An installed `HEATER=chamber` accepts only `TARGET=0`. Use `M141` or `M191` for chamber heating so homing and height checks run. |
| `M106`, `M107` | Optional `P0`, `P2` or `P3`. The default is `P0`. Only `M106` accepts `S` from 0 through 255, defaulting to 255. |
| `SET_FAN_SPEED` | `FAN=auxiliary_cooling_fan` or `FAN=chamber_circulation_fan` and `SPEED` from 0 through 1. |

Use `PRINT_START` as the entry point. This profile has no `START_PRINT`.
Mapped tool numbers select spools only. For example, `T1` can request a
manual change but `M104 T1 S220` would address a second extruder.

The inspector accepts compact commands such as `M104S215T0` and quoted
values in Klipper's extended commands. It flags missing, non-finite,
duplicate and unsupported parameters, including aliases for the same
target. It also rejects `M109 R220`, which leaves Klipper's `S` unset.
Use decimal values in traditional M-codes. The pinned
[command parser](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/gcode.py#L201-L216)
reads the exponent in `S2e2` as a separate parameter. The offline report
locates problems with `heater_target` or `fan_target` and a line number.

A clean report does not validate arbitrary G-code, expand macros, predict
travel or heater behavior, verify filament identity, or certify that a job
can print. These target checks cannot evaluate calibration, homing, mesh
state or chamber clearance at playback time. Review the slicer's start,
change and end sequences separately.

## Native virtual SD preflight

Since alpha.10, `operations.cfg` loads `[plus4_job]` after registering
the SD macros. Regenerate the printer and any Box include together.
A standalone simulator must expose [plus4_job.py](plus4_job.py) and
[job.py](job.py) as Klipper extras `plus4_job.py` and
`plus4_job_check.py`, respectively. The combined package supplies both.
Klipper refuses to connect if the required preflight module or SD aliases
are missing.

Each `M24` after `M23` and each `SDCARD_PRINT_FILE` scans the open file
selected by Klipper, with the same limits as the offline check. Loading
a file alone never approves it. Initial starts require position zero.
The scan yields to the reactor, rewinds the same file handle and checks
the selection, size and modification metadata before starting. Keep the
job unchanged throughout inspection and playback. These checks cannot
prevent a later edit.

With no tool map, omit all `T` commands, including `T0`. You can still
use `M600` for a manual change. Any configured guard rechecks its state
after scanning. Motion monitoring requires an armed lane.

With a map, the guard must confirm the loaded path and the first
requested tool must match the armed lane. Even a job without `T` commands
needs an armed mapped lane. Every requested lane must report filament on
an online Box. A failure leaves the job stopped. Correct the issue and
start again to run the full check. Use the supervised `RESUME` procedure
for a paused print. It checks the active path and pending change without
rescanning the file. Before native position restoration, the host checks
the original open handle, file identity, size, modification and status
change timestamps, and the current SD position against the file bounds.
A closed, reset, replaced or changed selection reports `file_changed`.
The job stays paused. Cancel it and inspect the file before starting
over. This is a metadata check. It cannot detect every edit or prevent
one after the check.

From alpha.15, `RESUME_BASE` accepts a single position restore from
the operations `RESUME` macro for the same open selection. Calling the
alias directly cannot skip the macro's homing, temperature, filament
or Box checks. A macro failure leaves no permission for a later restore.
Use `RESUME CONFIRM=FILAMENT_CHANGED` for a pending `M600`.

`CLEAR_PAUSE` refuses an active or paused SD job. Use `RESUME` with any
required confirmation or `CANCEL_PRINT`. Cancellation stops heating and
the three controllable fans, cancels the SD job and restores speed and
flow overrides to 100% on operations profiles. It clears pending manual
changes without disarming the Box. The file inspector rejects embedded
`CANCEL_PRINT` and `PLUS_FOUR_STOP` commands. Use `PRINT_END` for normal
completion.

On every operations stack, an external `M25` while printing calls Klipper's
`PAUSE` so it saves the state needed by `RESUME` and `CANCEL_PRINT`.
An inactive SD reader rejects `M25`. Keep this control out of slicer
files and use `M600` for manual changes.

Query `plus4_job` or inspect `job_preflight` in the printer status report
for the last result. It includes `checked`, `ok`, the initial tool and
slot, required and missing tools, the first offending line if known and
reason codes. For `lane_unavailable`, check the listed tools and their
Box connections. For `initial_tool_mismatch`, verify the loaded spool
and arm the correct lane. For `job_invalid`, run the offline inspector
for line details. Resetting the SD file clears the result. The report
omits filenames, raw G-code and comments.


### Progress during playback

On a checked virtual SD print, `M73 P60 R75` updates native Klipper
progress to 60% and supplies a 75-minute estimate to `plus4_job`.
`slicer_remaining_minutes` counts down by whole minutes of Klipper
`print_duration`, which excludes pauses. Speed changes do not rescale
the slicer's estimate. The next valid `R` replaces it. Console progress
updates still reach Klipper but cannot provide a job estimate.

Use integer minute values from 0 through 599999. Compact P, Q, R and S
fields are accepted. Only R supplies the estimate. A missing R leaves the
estimate alone. A malformed or duplicate R clears it. The estimate expires
after its zero-minute interval. Selection reset, cancellation and completion
remove the live fields. Klipper still handles its own P syntax and errors.

During uninterrupted playback `next_change` gives the next bare `M600`
or selection of a different tool. It contains the command, its one-based
line number and the mapped slot (`null` for `M600`). A repeated selection
of the active tool does not predict a pause. The forecast covers explicit
file commands only. It cannot predict macro effects, runout or time to a change.

For mapped jobs `remaining_tools` lists each tool once in order of its
next command beyond the current SD position. `refill_tools` filters that
list to confirmed empty, inactive lanes while printing. `required_tools`
and `missing_tools` retain the original preflight results. The status report
exposes these fields under `printer.job_preflight`.

Preflight indexes up to 65,536 tool and manual change commands using
UTF-8 byte offsets and line numbers. Above that limit, the whole job is
still checked, `next_change` is omitted and both live lists fall back to
first appearance in the file, removing tools after their last use. The
offline 64-entry sequence preview has a separate limit.

## Service geometry

`python -m unofficial.printer check-service measurements.json` validates a
local service area and reports travel distances. It has no printer connection.
Keep the measurements private. The file is a JSON object with these fields.

| Fields | Meaning |
| --- | --- |
| `entry`, `approach`, `cut`, `chute`, `brush_start`, `brush_end` | Six distinct XY pairs in mm. Both the cutter stroke and brush stroke follow a single axis. |
| `clearance` | One clear rectangle in machine coordinates, ordered as minimum X, minimum Y, maximum X, maximum Y. Every segment must fit. |
| `z`, `purge_mm`, `wipes` | Fixed service plane, positive extrusion length and number of brush round trips. |

The [planner](service.py) returns from the cutter before unloading. The
purge route begins only after the simulation confirms the replacement
path. It extrudes at the chute and returns to entry after wiping.
The simulator uses fictional coordinates and checks both CoreXY step
streams, the extruder and stationary Z. The file check cannot detect
obstructions, determine cutter contact, verify waste collection or plan
the transition from the printed part. No service move is installed.

The virtual SD inspector also checks `M220` and `M221` for a single
positive finite `S` percentage. This syntax check does not establish
a suitable print speed or flow. The optional screen controls have
narrower limits described in the [panel guide](../screen/README.md#paired-controls-on-213).
