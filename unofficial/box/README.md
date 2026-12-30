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
`PLUS4_BOX_STATUS BOX=box1` reports the four lanes, shared path and edge
count. Each switch transition also increments one of the four
`lane_changes` counters. The first sample sets the baseline. Before a
sample, presence and lane counters remain unknown. No callback can
start a feed, retry, RFID scan or tool change. The encoder count has
no calibrated distance conversion or
automatic runout action. Validate polarity and missed edges on a bench.

## Optional equipment

| Generator option | Extra in `klippy/extras/` | Behavior |
| --- | --- | --- |
| `--environment` | Built-in upstream sensors | AHT2X on I²C3 at address 56 and two MGB18 thermistors on PC1 and PC2. Telemetry only. |
| `--lights` | Built-in `output_pin` | Separate white and red lane indicators with low startup and shutdown values. |
| `--reader-probe` | [plus4_box_rfid.py](plus4_box_rfid.py) | Read the FM17550 version register on standard upstream SPI. |
| `--bench-drives` | [plus4_box_drive.py](plus4_box_drive.py) | Guarded, unloaded drive checks on an isolated bench. |
| `--retained-rfid` | [plus4_box_rfid.py](plus4_box_rfid.py) | Optional compatibility with an existing Box MCU advertising the FM17550 tag command. Excluded from the native reader path. |

Both reader modes and drive checks require known idle print and motion
states, an observed empty path and two seconds of stable inputs. If
`pause_resume` is loaded it must also report `is_paused` as false.
A simulator without `print_stats` or `idle_timeout` cannot invoke them.
The modes are independent of the stock `box_extras` and
`multi_color_controller` modules. Never assign the same pins to multiple
drivers or run another material controller alongside these extras.

### Reader identity and stationary tags

Each Box has two chip selects on PC6 and PC7 sharing SPI2. The first
reader covers A and B, the second C and D. Numbering continues across
Boxes. The two generator options for readers are mutually exclusive.

In the independent mode, `PLUS4_BOX_READER_ID READER=reader1` and
`PLUS4_BOX_READER_ID READER=reader2` each issue two fixed SPI reads on
their respective chip selects. Both must return the documented revision
to identify the part. The [FM17550 data sheet, sections 3.2.4.8 and 4.2](https://doc.chipmall.com/datasheet/rev_2412240058_fudan-micro-fm17550-qna-t-g_c80279230.pdf)
specifies VersionReg at 0x37 with value 0xA1. The command clocks out
`EE 00` in SPI mode 0 and checks the second reply byte. The probe performs
no register writes, RF operations or tag reads. Validate SPI2 routing
and the chip revision on the actual board.

The optional retained mode requires a compatible device identity and
MCU command dictionary. `PLUS4_BOX_RFID READER=reader1` samples a stationary
tag twice. The full responses must agree, with material in 1–99 and
palette entry in 1–24. Only those indices are exposed. They belong to
the reader's latest sample. The host cannot infer which lane presented
the tag, and it never assigns the result to a spool or rewrites inventory.
The new upstream MCU lacks this vendor command. Native spool identification
remains open.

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
The dryer heater PA3 and fan outputs PA4–PA6 are outside this profile.
No live drying, filament transport, cutting, runout recovery or multicolour
print changes have been validated or enabled.

## Replay a material change offline

[Transport](transport.py) is a dry-run model with no serial, network,
G-code, heater, cutter or motor interface. It consumes full independent
Moonraker object snapshots. It requires the enabled printer-side
`filament_switch_sensor filament` from the hardware profile, along with
`webhooks`, `print_stats`, `pause_resume` and all connected `plus4_box boxN`
objects. A raw diagnostic button or a stock controller snapshot cannot
substitute for these inputs.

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
