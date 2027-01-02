# Plus4 Box host

[Unofficial firmware](../README.md) · [Status adapter](__init__.py) · [Configuration generator](config.py)

Experimental support for one to four four-lane Boxes. The base configuration
uses standard Klipper MCU commands and needs no QIDI binary, motion macro,
template generator, saved variables or proprietary Moonraker component.
The host does not open a second connection to the USB device. Klipper owns it.

**For offline inspection and isolated bench development. Do not install or
flash this build on a working printer.** None of these host extras has
been commissioned against a physical Box running the new MCU image.

## Generate an include offline

From the repository root, preview a synthetic two-Box configuration.

```sh
python -m unofficial.box \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO1-if00 \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO2-if00
```

The order of the arguments determines the Box numbers and lane indices.
Verify each device physically before commissioning. A by-id pattern alone
cannot distinguish other boards using the same processor. Keep generated
includes and machine-specific USB identities outside Git. The command prints
to stdout and does not scan devices or edit the printer configuration.

For simulation, place [plus4_box.py](plus4_box.py) in the pinned
`klippy/extras/` directory. Append the rendered sections to the simulator's
printer configuration. Each `[plus4_box boxN]` expects its own
`[mcu mcu_boxN]`. Run the Box tests independently with
`python -m pytest -q unofficial/tests -k box`.

The four lane switches on PA0, PB3, PA13 and PA7 report presence when
low. PB1 is the shared path signal and PB0 is the motion encoder. Both
have pull-ups. One Klipper `buttons` group polls all six pins together.
The group must be dedicated to these inputs. At startup the host sets
bit 7 in the controller's initial comparison value. No physical scan of
six pins can equal it, so the first debounced scan produces a report even
when every input is low. The pinned Klipper decoder uses the same bit to
deliver that first callback. The Box strips the bit before interpreting
the switches. This requires no change to the controller firmware.

An online Box with no report still has unknown inputs. The guard requires
a fresh sample, the occupied toolhead switch, two stable seconds and
explicit confirmation of the loaded lane. No filament movement is needed.

`PLUS_FOUR_BOX_STATUS BOX=box1` reports the four lanes, shared path and edge
count. Each switch transition also increments one of the four
`lane_changes` counters. The first sample sets the baseline. Before a
sample, presence and lane counters remain unknown. No callback can
start a feed, retry, RFID scan or tool change. The encoder counts
transitions. There is no assumed distance per edge.
Validate polarity and missed edges on a bench.

Use the spelled-out `PLUS_FOUR_` prefix for these commands. The
[pinned Klipper command parser](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/gcode.py#L201-L216)
splits a name such as `PLUS4_BOX_STATUS` after the digit.

## Optional equipment

| Generator option | Extra in `klippy/extras/` | Behavior |
| --- | --- | --- |
| `--environment` | Built-in upstream sensors | AHT2X on I²C3 at address 56 and two MGB18 thermistors on PC1 and PC2. Telemetry only. |
| `--lights` | Built-in `output_pin` | Manual white and red lane lights with low startup and shutdown values. |
| `--indicators` | [plus4_box_indicators.py](plus4_box_indicators.py) | Automatic lane guidance with `--runout-guard`. Exclusive with `--lights`. |
| `--reader-probe` | [plus4_box_rfid.py](plus4_box_rfid.py) | Read the FM17550 version register on standard upstream SPI. |
| `--stationary-tags` | [plus4_fm17550.py](plus4_fm17550.py) and [plus4_box_rfid.py](plus4_box_rfid.py) | With `--reader-probe`, allow a manual read of one standard spool on isolated diagnostics. |
| `--air-test` | [plus4_box_air.py](plus4_box_air.py) | Single cold fan pulse in isolated diagnostics with `--environment`. |
| `--bench-drives` | [plus4_box_drive.py](plus4_box_drive.py) | Guarded, unloaded drive checks on an isolated bench. |
| `--runout-guard` | [plus4_box_guard.py](plus4_box_guard.py) | Optional native pause for one operator-confirmed loaded lane. |
| `--observe-motion` | [plus4_box_motion.py](plus4_box_motion.py) | With `--runout-guard`, measure encoder gaps on the armed Box. |
| `--motion-distance MM` | [plus4_box_motion.py](plus4_box_motion.py) | With `--runout-guard`, pause if enough scheduled extrusion passes without a fresh edge on the armed Box. |
| `--tools FILE` | [plus4_tools.py](plus4_tools.py), `plus4_job.py`, `plus4_job_check.py` | Virtual SD file checks and supervised slicer tool changes through the guard and M600. |
| `--retained-rfid` | [plus4_box_rfid.py](plus4_box_rfid.py) | Optional compatibility with an existing Box MCU advertising the FM17550 tag command. Excluded from the native reader path. |

Both reader modes and drive checks require known idle print and motion
states, an observed empty path and two seconds of stable inputs. If
`pause_resume` is loaded it must also report `is_paused` as false.
A simulator without `print_stats` or `idle_timeout` cannot invoke them.
The modes are independent of the stock `box_extras` and
`multi_color_controller` modules. Never assign the same pins to multiple
drivers or run another material controller alongside these extras.

### Supervised runout pause

The optional `[plus4_box_guard]` section covers all independent Boxes in
the include. It requires the [printer operations profile](../printer/README.md)
with virtual SD, print statistics, pause/resume, idle timeout and the
printer filament switch. It starts disarmed on every connection and
forgets its lane on shutdown or disconnect. Include the companion
[plus4_box_motion.py](plus4_box_motion.py) alongside the guard even if
motion monitoring is disabled. The diagnostics profile
does not use it. The following commands describe the simulation interface.

| Command | Effect |
| --- | --- |
| `PLUS_FOUR_BOX_ARM SLOT=slot0 CONFIRM=LOADED` | Manually identify the loaded lane while idle. Accepts `slot0` through `slot15`. |
| `PLUS_FOUR_BOX_GUARD_STATUS` | Report state, current lane and latch reason. |
| `PLUS_FOUR_BOX_GUARD_CHECK` | Recheck the armed lane immediately. The print start and resume macros call this check. A latch blocks both. |
| `PLUS_FOUR_BOX_DISARM` | Clear supervision after finishing or cancelling a job, with the printer idle. |

Arming requires at least two seconds of stable readings. The selected
lane must be present. Only its Box may have an occupied shared path,
and the enabled printer switch must detect filament. Several spools
may be present. These observations cannot identify the physical loaded
spool. The operator must check the complete path independently. An SD
job cannot arm or disarm the guard.

Every 200 ms the host checks the lane, all shared paths and the printer
switch. Changes to the selected lane counter or any path counter catch
observed removal and reinsertion between checks. A loss of evidence or
a gap longer than one second latches `runout`. By default the encoder
does not trigger a runout. The detector cannot catch transitions missed
by the sensors.

An armed guard requests at most one [native Klipper pause](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/pause_resume.py#L47-L67)
for the same active virtual SD print. If the lane is lost during the
initial file seek or a resume, the guard waits for that same SD worker
to enter the printing state. It discards the pause request if the
worker stops or changes. It waits for the current G-code command
and checks for an existing pause again. Long commands can delay
the request. The printer's own runout handling remains enabled. Direct
commands can bypass macro checks. A pause leaves heater targets unchanged.
The guard cannot stop a job if the host fails.

For a manual replacement, verify the complete new path. Once both
virtual SD and native pause are settled with no motion and two stable
seconds of evidence, issue the arm command again. This clears a latch
and establishes a new lane without resuming. If verification fails,
cancel the job and disarm while idle. The guard performs no feeding,
retraction, retry, heating, parking or automatic resume.

Moonraker exposes `plus4_box_guard` with `state` (`disarmed`, `armed` or
`runout`), `slot`, `latched`, `reason` and `pause_requested`. Only an armed
guard reports a slot. A request does not confirm that pausing succeeded.
Check `pause_resume` and `print_stats` separately. Coverage is synthetic.

### Observe encoder gaps

Use `--observe-motion` with `--runout-guard` in either the combined
stack or the Box generator. Leave out `--motion-distance`. Arm the lane
manually. Runout, invalid history and lost inputs still latch the guard.
Distance alone cannot trigger a pause in this mode.

Read `plus4_box_guard.motion_observation` or use
`PLUS_FOUR_BOX_GUARD_STATUS` to inspect one uninterrupted printing interval.

| Field | Meaning |
| --- | --- |
| `samples` | Position samples including the initial baseline. |
| `edges` | Changes on the armed Box encoder after the baseline. |
| `multiple_edge_samples` | Polls with more than one edge. Their individual positions are unknown. |
| `max_advance` | Largest sampled `motion_advance` in mm since the interval began. A poll with a new edge resets the current advance before measurement. |

Pause or completion preserves the last interval. Read it before resuming,
re-arming or disarming. A new SD worker starts a fresh interval. Compare
several controlled feed, retract and re-prime observations with physical
measurements. A zero maximum can mean every poll saw an edge. These
samples cannot establish the exact spacing between pulses or select a
stall threshold automatically.

### Calibrated encoder stall check

This option has **no default distance**. Use a positive finite threshold
in millimetres of filament, calibrated for the encoder and material path.
The following 5 mm value is a synthetic test input. No threshold has been
validated on a physical Box.

```sh
python -m unofficial.box --runout-guard --motion-distance 5 --indicators \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO1-if00
```

The generator adds `motion_distance` to `[plus4_box_guard]`. With a
distance, motion observation or a tool map, print start and resume checks
require an armed lane. An external spool can use the disarmed guard when
all three options are omitted.

During a virtual SD print, the guard reads the [pinned extruder's past
position](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/kinematics/extruder.py#L256-L259)
at the main MCU's estimated print time. This represents scheduled steps
up to that instant. It excludes queued future travel and cannot verify
physical delivery. The first printing sample after start or resume sets
the baseline, so travel before that poll can be missed. Polling normally
takes 200 ms. Monitoring stops at virtual SD end-of-file. Finish jobs
with `PRINT_END` or `END_PRINT` so the packaged `M400` waits for queued
steps. Without that wait, extrusion can continue after monitoring ends.

An edge on the armed lane's Box resets the reference to
the furthest sampled position. A retract and return to that position add
no new advance. Each Box has one shared encoder, so an edge cannot
identify a lane, direction or material. Edges on other Boxes are ignored.

At or above the configured net forward distance without an edge,
`reason` becomes `motion_stall` and the guard requests one native pause.
The optional red indicator identifies the lost lane. Inspect the path,
spool and encoder. Stopping SD dispatch can leave queued steps in flight.
Wait for native pause, inactive virtual SD and `idle_timeout` reporting
`Ready` or `Idle`. Allow the guard to sample that settled pause before
verifying a fresh edge on the same Box. If motion resumes, wait for the
pause to settle and verify another edge. After two stable seconds,
manually confirm the original lane.
Re-arming never resumes the job. A reset counter, invalid position or
clock reading, or an extruder stepper detached from its configured
motion queue latches `offline`. Cancel the job and investigate before
arming again. This extra issues no motion, heater or transport commands.

The calibrated guard adds `motion_distance` and `motion_advance` in
millimetres to its status, plus `motion_active` and `lost_slot`. Advance
freezes at the stall for inspection. A cancellation permits manual
disarm while idle. Disarming, re-arming or disconnecting clears evidence.

### Supervised slicer tool changes

The optional `[plus4_tools]` extra uses the [same JSON map as the
replay](#map-slicer-tools-to-spools). The following command renders a
synthetic four-Box include for the example map.

```sh
python -m unofficial.box --runout-guard --tools tools.json \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO1-if00 \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO2-if00 \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO3-if00 \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO4-if00
```

The include contains only the configured tool numbers and lane assignments,
such as `t0: slot0` and `t1: slot15`. Keep the input map and staged profile
private. Each tool needs a distinct lane on an installed independent Box.
The extra requires the operations macros, including `M600`, plus the runout
guard. The normal start and resume macros require a mapped lane to be armed.
Load the Box include **after** [operations.cfg](../printer/operations.cfg).
Since alpha.10 the operations file owns `[plus4_job]`. Regenerate both
includes together so the section appears exactly once. The packaged
host includes [plus4_job.py](../printer/plus4_job.py) and its file checker
[job.py](../printer/job.py) as `plus4_job_check.py` in `klippy/extras/`.
Both are required for every virtual SD job.

The simulated sequence for a change from T0 to T1 is as follows.

1. The operator verifies the complete loaded path and confirms `slot0`
   with the guard while idle. An active virtual SD job's bare `T0`
   validates the current assignment and continues without a pause.
2. Preflight requires a spool in `slot15`. If it disappears while T0 is
   printing, the job's bare `T1` still records the request and calls
   `M600` once. Restock the lane manually. The print must pause before
   the next SD command. The operator is responsible for the filament change.
3. The previous Box's shared path must register a release. A switch
   transition latches the guard. Once the new path is verified and stable,
   `PLUS_FOUR_BOX_ARM SLOT=slot15 CONFIRM=LOADED` re-arms supervision.
   A different lane or an unchanged old path fails the check.
4. The print remains paused. The `RESUME CONFIRM=FILAMENT_CHANGED` macro
   checks the job, pending M600, guard and target again before invoking
   native resume. Native resume can restore position. The pending request
   clears after resume or cancellation, and on shutdown or disconnect.

For a runout or standalone `M600` without a pending tool request, the
guard remembers the original lane while reporting no active tool.
Re-arm that same lane to recover the paused job. To choose a different
lane without a slicer tool request, cancel the job and reconfigure while idle.

The host registers T0 through T15, including unmapped numbers so that
a missing assignment in that range raises an error. A request must be
a bare command from the running virtual SD job. A trailing semicolon
comment is allowed. Use the packaged job check before simulation.
The parser may ignore unsupported commands outside the registered range.
Direct Klipper commands can bypass the macros.

Moonraker's `plus4_tools` reports `mapping`, `active_tool`, `pending_tool`,
`pending_slot`, `source_slot` and `change_stage`. The active tool follows
the confirmed guard lane. During a transfer `source_slot` records the
original lane even after the guard latches. It clears on resume or cancellation.
The stage is `null` outside a pending tool request. During a manual transfer
the host derives it from the same paused job, path counters, switch
readings and guard timer. A query never refreshes the guard or resumes SD.

| Stage | Meaning |
| --- | --- |
| `settling` | SD stopped and the toolhead has yet to report idle. |
| `release` | The original path has not registered a release, even if its lane is now empty. |
| `refill` | The requested lane is empty. |
| `load` | The old path cleared and the requested lane has a spool. All paths are clear. |
| `filament` | The target Box path is occupied but the printer switch is empty. |
| `stabilizing` | The guard is waiting for two seconds of unchanged readings. |
| `confirm` | The requested path is stable. Check the actual loaded lane before manually arming it. |
| `armed` | The guard confirms the requested lane. The operator must still verify the printer before resuming. |
| `check` | A complete transfer cannot be established. Check the pause, guard and sensors. |

The same-Box case still requires a release and reoccupation of its shared
path. A new encoder edge during stabilization restarts the wait.

Presence cannot establish spool identity. Material, color, temperature
and purge requirements remain operator checks. This extra never feeds,
cuts, heats, parks or resumes automatically. It has only synthetic coverage.

### Automatic lane indicators

Add `--indicators` to either supervised profile. For example, this
single-Box simulation uses runout supervision without a tool map.

```sh
python -m unofficial.box --runout-guard --indicators \
  --device /dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO1-if00
```

One `[plus4_box_indicators]` covers all independent Boxes. Every 200 ms
the extra reads the guard and current inputs. White marks the confirmed
lane. Red marks the lane that needs attention. During a tool change,
red always points to the requested lane. Check the pause and verify the
physical path before handling filament.

| Moonraker `state` | `white_slot` | `red_slot` | Meaning |
| --- | --- | --- | --- |
| `off` | — | — | Disarmed, starting, stopped or missing trustworthy readings. |
| `armed` | Confirmed | — | The guard still verifies the operator's selection. |
| `refill` | Confirmed | Empty | Printing continues. A future tool command needs the empty lane. |
| `runout` | — | Lost | The guard latched outside a pending tool change. |
| `change` | Confirmed | Requested | A mapped tool change paused the job. The original lane is still armed. |
| `verify` | — | Requested | The guard latched during the change. Verify release and replacement before re-arming. |
| `ready` | Requested | — | The requested lane is armed. The job still awaits manual confirmation and resume. |

The `refill` and `change` patterns use the same colors. Always check the
print state separately. A refill warning alone never pauses or moves
filament. If several future lanes are empty, the red light follows the
next use in the checked file. Jobs above the [forecast limit](../printer/README.md#progress-during-playback)
fall back to original tool order. Filling the lane or passing its last
use clears that indication. A pending tool request or latched guard takes
priority. Older jobs without live refill data keep the normal armed state.

The `plus4_box_indicators` object reports the last scheduled state.
Slots use `slot0` through `slot15`, with `null` for an unlit color. A
disabled switch, offline Box or uncertain tool pause turns guidance off.
After a guard sampling gap or offline latch, re-arm to restore guidance.
The lights cannot confirm identity, successful pausing or physical output.

Each Box uses active-high white/red pairs A PA1/PA2, B PB4/PB5,
C PA14/PA15 and D PC4/PC5. The extra reserves those pins directly with
Klipper's output scheduler, with low startup and MCU shutdown values.
It requests lights off before a normal restart. If communication fails,
the host cannot guarantee delivery of an off command. Never rely on a
light as a safety interlock. The extra exposes no `SET_PIN` aliases and
issues no G-code, motion, heating, feeding or pause commands.

### Reader identity and stationary tags

Each Box has two chip selects on PC6 and PC7 sharing SPI2. The first
reader covers A and B, the second C and D. Numbering continues across
Boxes. The two generator options for readers are mutually exclusive.

With the independent version probe, `PLUS_FOUR_BOX_READER_ID READER=reader1` and
`PLUS_FOUR_BOX_READER_ID READER=reader2` each issue two fixed SPI reads on
their respective chip selects. Both must return the documented revision
to identify the part. The [FM17550 data sheet, sections 3.2.4.8 and 4.2](https://doc.chipmall.com/datasheet/rev_2412240058_fudan-micro-fm17550-qna-t-g_c80279230.pdf)
specifies VersionReg at 0x37 with value 0xA1. The command clocks out
`EE 00` in SPI mode 0 and checks the second reply byte. The probe performs
no register writes, RF operations or tag reads. Validate SPI2 routing
and the chip revision on the actual board.

The optional retained mode requires a compatible device identity and
MCU command dictionary. `PLUS_FOUR_BOX_RFID READER=reader1` samples a stationary
tag twice. The full responses must agree, with material in 1–99 and
palette entry in 1–24. Only those indices are exposed. They belong to
the reader's latest sample. The host cannot infer which lane presented
the tag, and it never assigns the result to a spool or rewrites inventory.
The upstream MCU lacks this vendor command. The independent reader below
uses only the standard Klipper SPI transport.

### Independent spool reader

Prepare a new diagnostics stack with `--device "$BOX_BY_ID" --reader-probe
--stationary-tags`. The latter option excludes printer operations, lane
drives and cold fan tests. Version detection alone never starts a tag scan.
Do not use the tag option on an unverified board.

On an isolated bench the explicit command is
`PLUS_FOUR_BOX_TAG READER=reader1 CONFIRM=STANDARD_SPOOL`. Present one
stationary, authorized standard spool. The reader checks its version
and performs two independent RF cycles. It uses the
[FM17550 built-in commands, sections 3 and 14](https://doc.chipmall.com/datasheet/rev_2412240058_fudan-micro-fm17550-qna-t-g_c80279230.pdf)
and the [documented standard spool format](https://github.com/DnG-Crafts/QIDI-RFID).
Only single-level, four-byte identity Classic 1K tags with standard
spool access and data in block 4 are supported. A collision, timeout,
checksum error, unsupported tag, changed inputs or disagreement rejects
the sample. The host turns the RF field off after each attempt and
registers a field-off message with Klipper for MCU shutdown.

A verified sample reports material, palette and manufacturer codes.
Identifiers and raw blocks are omitted from the status. A change of
Box inputs invalidates the cached reading. Moving a tag by hand may
not change any switch. The sample identifies neither lane nor current
spool ownership. Never use it to select a lane automatically. The tests
emulate chip registers. They cannot establish RF coupling, real card
timing or actual antenna shutdown.

### Cold fan identification

The default profile leaves all three fans unassigned. To review the
optional test configuration offline, stage a separate diagnostics stack.

```sh
python -m unofficial prepare --device "$BOX_BY_ID" --environment \
  --air-test --out artifacts/cold-box
python -m unofficial verify --out artifacts/cold-box
```

Only an isolated, cold, empty Box with the independent MCU target is
eligible. Confirm the board revision and fan routing separately. The
option excludes virtual SD playback, printer heaters and bench drives.
It requires an idle printer, an empty path, four empty lanes, two seconds
of stable inputs and readings above 0 and below 35 °C from both NTCs.

The test command is `PLUS_FOUR_BOX_AIR_TEST BOX=box1 FAN=B CONFIRM=COLD_EMPTY`.
Choose `A` (PA4), `B` (PA5) or `BOARD` (PA6). The extra queues a one-second
pulse with a two-second MCU duration limit and a three-second cooldown
per Box. Startup and shutdown values are low. No general pin control is
registered. Status in `plus4_box_air box1` records the last request and
cooldown. Only a physical check can establish whether a fan spun and
which way air flowed. The output has no tachometer feedback.

### Drive limits and excluded outputs

The optional drive extra restricts its Klipper `MANUAL_STEPPER` entry
to an explicit `CONFIRM=EMPTY_BOX`, one of the `plus4_lane0` through
`plus4_lane15` steppers and an integer absolute `MOVE` target.
All four lanes must indicate empty. Each command changes position by
exactly 1 mm within −1 to +1 mm, at 1 mm/s and 5 mm/s².
The driver requests motor disable even when a move fails. It rejects
speed overrides, axis registration and position resets. It removes the
lane's separate `STEPPER_BUZZ`, `SET_STEPPER_ENABLE` and optional
`FORCE_MOVE` command entries in the pinned Klipper dispatcher. Other
steppers and the global motor-off path retain their usual behavior.
Sensor states alone cannot establish that the drive is mechanically
disconnected.

The host leaves PA9 and PA10 unassigned. They were output mirrors in
the older implementation and must not be treated as physical inputs.
The dryer heater PA3 remains unassigned in every generated hardware profile.
Only the isolated cold test uses PA4–PA6.
No physical drying, filament transport, cutting, runout recovery or
multicolour printing has been validated.

### Dryer replay

[The dryer model](dryer.py) runs offline with synthetic feedback.
`python -m unofficial.box.dryer --box 1 --target 40 --seconds 600 < samples.jsonl`
consumes one JSON object per line. Each contains `now`, `sampled_at`
(monotonic seconds), boolean `airflow`, `status` and an optional
`action` of `start`, `observe` or `stop`. Use the independent query
with print, pause and virtual SD states, Box inputs, AHT and both
heater probes. A row with only `now` advances the clock. A row of
`{"action":"power_lost"}` ends the cycle.

The model sequences fan startup, warmup, timed hold, hysteresis and
cooldown. Missing or inconsistent probes, stalled warming, stale data,
loss of airflow and printer activity latch faults. The simulated hold
begins when air first reaches target. The model uses synthetic limits.
It cannot establish safe heating parameters. There is no fan feedback
on the current profile. Never infer actual airflow from a fan command.

The separate file-output test queues simulated PA3 through PA6
transitions and decodes the MCU packets. Only the temporary test extra
does this. Neither the CLI nor the generated Klipper profiles control
a physical dryer.

## Replay a material change offline

The file-output simulator consumes the model's signed feed requests.
A synthetic load, change and unload produce step packets for lanes A and B.
The test checks the actual pin assignments, direction counts and return
to origin. All feed distances are synthetic. The test does not establish
the filament path length or apply force to a drive.

[Transport](transport.py) is a dry-run model with no serial, network,
G-code, heater, cutter or motor interface. It consumes full independent
Moonraker object snapshots. It requires the enabled printer-side
`filament_switch_sensor filament` from the hardware profile, along with
`webhooks`, `print_stats`, `pause_resume` and all connected `plus4_box boxN`
objects. A raw diagnostic button or a stock controller snapshot cannot
substitute for these inputs.

With `path_changes` counters, each shared path must advance by one
when its switch changes and remain constant otherwise. A hidden release
and re-entry, reset or missing counter on any Box stops the rehearsal.
Older recordings without counters on every Box can still be replayed
if the field is omitted throughout. Those traces cannot show a brief
interruption between samples.

The following example runs entirely with synthetic data. Run it from the
repository root. Time limits and encoder counts here are example replay
values only.

```python
from unofficial.box.transport import Transport

plan = Transport(max_age=2, stall_timeout=3, operation_timeout=6)
snapshot = {
    "webhooks": {"state": "ready"},
    "print_stats": {"state": "standby"},
    "pause_resume": {"is_paused": False},
    "filament_switch_sensor filament": {"enabled": True},
    "plus4_box box1": {
        "online": True,
        "motion_mode": "polling",
        "auto_insert": False,
        "present": [True, True, False, False],
    },
}
trace = [
    # Request, lane, shared path, printer switch, cumulative encoder edges
    ("select", "slot0", False, False, 0),
    ("load", None, False, False, 0),
    ("observe", None, True, False, 1),
    ("observe", None, True, True, 2),
    ("change", "slot1", True, True, 2),
    ("observe", None, True, False, 3),
    ("observe", None, False, False, 4),
    ("load", None, False, False, 4),
    ("observe", None, True, False, 5),
    ("observe", None, True, True, 6),
]
for t, (request, lane, path, downstream, edges) in enumerate(trace):
    snapshot["plus4_box box1"].update(path_occupied=path, motion_edges=edges)
    snapshot["filament_switch_sensor filament"]["filament_detected"] = downstream
    print(plan.step(snapshot, sampled_at=t, now=t, action=request, slot=lane))
```

For a recorded trace, run
`python -m unofficial.box replay --max-age 2 --stall-timeout 3 --operation-timeout 6 < trace.jsonl`.
The earlier `python -m unofficial.box.transport` entry point remains available.
Each line has `status`, `sampled_at`, `now`, optional `action` and optional
`slot`, corresponding to the method arguments above. Times are seconds
on one monotonic clock. Preserve the actual acquisition timestamp when
processing delayed data. A line containing only `{"now": 12}` advances
the replay clock without a sensor update. Use `{"action": "power_lost"}`
to model a disconnect. The planner cannot detect silence while no clock
ticks or snapshots arrive.

| Request or event | Result |
| --- | --- |
| `select` | Select a present lane by global index, `slot0` through `slot15`, with a clear path. Inserting a spool never selects it. |
| `load` | Await path occupancy, then printer filament detection, each with new encoder evidence and a separate observation. |
| `unload` | Await the printer switch clearing, then the shared path clearing, again with encoder evidence. |
| `change` | Remember a different present lane. After a confirmed unload, select the target and wait for a separate `load` request. |
| `observe` | Check state and sensor consistency. Losing a loaded lane or downstream filament latches `runout`. |
| `reset` | Clear a latched fault or runout only from a fresh, idle, unoccupied snapshot. Selection and loaded-lane identity remain cleared. |

Print and pause states prevent new operations. An interrupted transition,
stalled or reset encoder, stale input, switched Box membership, conflicting
paths or lost power invalidates the simulated lane ownership. A new
instance never infers a lane from an already occupied path.

The order of PB1 and the printer filament switch is a hypothesis for
testing. The shared encoder cannot identify which drive moved or prove
filament direction, nozzle engagement, geometry or travel distance.
`loaded_slot` here records which simulated request completed. It must not
be used as an actuator interlock or as evidence of a physical load.

### Map slicer tools to spools

For a replay with known spools, supply a local JSON file such as
`tools.json`. Each tool (`T0`–`T15`) maps to one distinct lane
(`slot0`–`slot15`), a short material label and an optional RGB color.
Here T0 uses lane A of Box 1 and T1 uses lane D of Box 4.

```json
{
  "T0": {"slot": "slot0", "material": "PLA", "color": "#336699"},
  "T1": {"slot": "slot15", "material": "PETG-CF"}
}
```

```sh
python -m unofficial.box replay --tools tools.json \
  --max-age 2 --stall-timeout 3 --operation-timeout 6 < trace.jsonl
```

Pass the same dictionary as `tools=` to `Transport` in Python. In the
trace above, include `"lane_changes": [0, 0, 0, 0]` in each Box's starting
status. Replace `slot` with `tool` for `select` and `change` requests. A
single-Box trace can use `slot1` for T1 in the map. One example input
line selects T0 on a single Box.

```json
{"sampled_at":0,"now":0,"action":"select","tool":"T0","status":{"webhooks":{"state":"ready"},"print_stats":{"state":"standby"},"pause_resume":{"is_paused":false},"filament_switch_sensor filament":{"enabled":true,"filament_detected":false},"plus4_box box1":{"online":true,"motion_mode":"polling","auto_insert":false,"present":[true,true,false,false],"lane_changes":[0,0,0,0],"path_occupied":false,"motion_edges":0}}}
```

The [inventory](inventory.py) checks the first snapshot against the
operator's map. It accepts labels only for present lanes when the sample
is fresh, the printer is idle and both paths are clear. A tool on a
missing Box has `present: null`.
Each report includes `tools`, `selected_tool`, `loaded_tool` and
`target_tool`. A tool's `confirmed` flag describes continuity of the
manual assignment. Sensors cannot verify the material, color or identity
of a spool. The replay never sends a tool command to the printer.

Increment each lane's counter on both removal and insertion. A change of
two invalidates the label even when presence looks unchanged. A change
on the active lane during loading, printing or unloading latches runout.
Faults and runout clear every confirmation. After any necessary `reset`,
check the spool against the original map and submit a new full snapshot
with `"action":"confirm","tool":"T0"` while idle with clear paths. This
restores the matching label without selecting or loading a tool. For a
different material, start a new replay with a corrected map.

Keep traces and maps private. A switch event missed by the controller, or
a restart that preserves the same apparent state, can escape detection.
Include a `power_lost` event at observed disconnects. Earlier firmware
without lane counters supports only the slot-based replay.

## Moonraker

Intersect `unofficial.box.OBJECTS` with the printer's registered objects.
Pass the complete `printer.objects.query` response's `status` dictionary
to `unofficial.box.status_report`. Merge subscription deltas into a full
snapshot first. The adapter returns a JSON-ready view of the backend,
online Boxes, lanes, readers, operation state and data-quality issues.

The adapter can also interpret an existing 2.1.x host during migration.
It counts online flags, preserves unknown lane states and keeps the
adapter's `active_slot` distinct from `loaded_slot`. The external spool
`slot16` is never counted as a fifth Box. The independent driver leaves
loaded-slot identity unknown because a shared path signal cannot identify
the loaded lane.

## Evidence

- [Reference pin map](../../docs/integrations/HAPPY-HARE-INTEGRATION.md)
- [Live status schema](../../docs/firmware/FIRMWARE-2.1.1-LIVE-REVIEW.md)
- [Polling and automatic insertion findings](../../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md)
- [Protocol evidence for retained readers](../../analysis/github-releases/qidi-klipper-1.7.0-box-source/box_rfid.py)
- [Pinned Klipper button implementation](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/buttons.py)
