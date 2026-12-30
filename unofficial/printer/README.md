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
Wiring choices follow the factory and modified toolhead layouts. No saved PID
constants for the bed, hotend or chamber, measured Hall readings, input shaper
values, Beacon models, meshes or machine identifiers are embedded.

## Beacon host integration

The [pinned Beacon host module](https://github.com/beacon3d/beacon_klipper/blob/7c71e984abfa889721b36409989ed34067d40240/beacon.py)
requires NumPy. It can run without its updater, in which case it omits the
probe firmware version check. It still expects a compatible Beacon MCU
and sensor firmware. The rendered mesh has no faulty-region interpolation,
so it does not require SciPy for that feature.

Beacon takes the physical bed center for proximity homing and applies its
own XY offsets. Stock `safe_z_home` takes an already offset nozzle position.
Beacon homes Y before X and checks for a loaded model before probing Z.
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
  cooling. Cancellation and idle timeout turn off the heaters, those fans
  and the beeper. They send no park, retract or motor-release commands.
  Hotend and chamber heater fans remain under dedicated thermal control.
- [Operations](operations.cfg) adds virtual SD, object exclusion, arcs and
  slicer entry points. `PRINT_START` requires homed axes, a completed Z tilt,
  a loaded mesh, filament when the switch is enabled, valid requested targets
  and local PID calibration. It expects `BED`, `HOTEND` and optional `CHAMBER`
  or `BED_TEMP`, `EXTRUDER_TEMP` and optional `CHAMBER_TEMP`. It performs no
  automatic homing, leveling, purge or tool change. Re-homing after tramming
  and correct mesh selection remain operator responsibilities.
- Native pause preserves the G-code state. Resume checks homing, filament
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
