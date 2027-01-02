# Plus4 Unofficial 0.1.0-alpha.18

[Stock compatibility](PARITY.md) · [Printer](printer/README.md) · [Screen](screen/README.md) · [Box](box/README.md) · [Board settings](configs/README.md) · [Builder](plus4_firmware.py)

**Experimental bench release.** See [Install with hlab](INSTALL.md) for the single ARM64 host ZIP.
The X-7 V1.0 ARM64 package builds from upstream source without a QIDI firmware
download, compiled vendor module, printer backup or saved calibration. It has
no operating system or flasher. Installation leaves stock services running.
Permanent activation requires a separate request and clean boot evidence. Physical boot, recovery and printing remain unverified.

**Regenerate older commissioning profiles.** Klipper reads legacy commands
such as `PLUS4_STOP` and `PLUS4_BOX_STATUS` as `PLUS4`. In earlier alphas
it could skip the stop macro on cancellation, idle timeout or print end.
Since alpha.5 the commands use `PLUS_FOUR_STOP` and `PLUS_FOUR_BOX_*`. Replace
any matching calls in external macros and regenerate the profile and any
Box includes together. Do not depend on the old commands.

**Regenerate operations profiles created before alpha.10.** Keep your
measurements and any private JSON tool map. Rebuild the printer and Box
includes together. The virtual SD file check now lives in `operations.cfg`
and runs even without a Box. Mixing generations can duplicate or omit
`[plus4_job]`. Use the matching host extras from this package.

**Regenerate operations profiles for alpha.12.** Use the new host extras,
panel client and macros together. Older stacks lack the resume file check
or cancellation cleanup. The paired controls can now cancel a print
after two separate touches. Keep controls off during initial panel tests.

**New in alpha.17.** [Native hlab trials](REMOTE.md#temporary-service-trial)
can start a temporary Klippy process with three file transports. The user
service manager ends the trial after two minutes. No printer service is
replaced or restarted. Production activation remains unqualified.

**Alpha.16.** [Remote staging through hlab inventory](REMOTE.md)
checks one stock 2.1.3 Plus4 and can place an inactive Klippy bundle in
a private directory. The separate ARM64 runtime leaves system Python and
glibc alone. The `--retained-box` option accepts a stock Box 1.1.1 for
diagnostic inputs only. There is no service switch or controller flash.

**Alpha.15.** During a [supervised tool change](box/README.md#supervised-slicer-tool-changes)
the 2.1.3 print page shows when the old path clears, when the new path
is settling and which slot needs manual confirmation. Direct calls to
`RESUME_BASE` are refused. Use `RESUME` and the required filament change
confirmation so the operations checks run before position restoration.

**Alpha.14.** The [print page](screen/README.md#manual-changes-on-the-213-printing-page)
previews the next mapped tool or `M600`. When multiple future lanes are
empty, the screen and optional Box lights prioritize the one needed
soonest. Install the matching Klipper extras and screen client together.

**Alpha.13** added
[remaining print time](printer/README.md#progress-during-playback),
[early Box refill warnings](box/README.md#automatic-lane-indicators)
and [paired job navigation](screen/README.md#paired-controls-on-213).
These use existing operations profiles. No new pins or motion commands
are required.

## What works and what still needs hardware

| Component | Implemented | Remaining limits |
| --- | --- | --- |
| [Printer](printer/README.md) | Sensor diagnostics, stock or Beacon profiles, private measurement capture, dual Z and CoreXY, optional measured PID and input shaper settings, guarded print macros, manual filament changes and checks for incompatible tool, heater and fan commands | Calibration quality, probe switching, cutter, wipe and purge travel still require commissioning. Printing is disabled by default. |
| [Screen](screen/README.md) | Session replay, status refresh after ready or wake events, bed and chamber readings, active tool labels, prompts for manual changes, runout and stalls, and Box climate selection on 2.1.3 | The panel needs its resident UI. There is no TFT image or independent on-panel OS. The paired 2.1.3 session supports the case light, idle heater shutdown and cooling, speed and flow reductions, pause and two-touch cancellation. GLOBAL startup on ready requires a separate opt-in. |
| [Box](box/README.md) | USB Klipper target, four polled lanes per Box, path and encoder inputs, climate telemetry, reader identification, stationary spool reads, cold fan pulses, unloaded drive checks, supervised T0 through T15 changes, optional lane lights, runout pause and encoder stall detection | Loaded transport and dryer heat run in file-output simulation only. The independent reader needs physical validation. |
| [Beacon](printer/README.md#beacon-host-integration) | Pinned Python extra, proximity profile, model checks and optional accelerometer mapping | The optional probe retains its own compatible firmware and requires NumPy and measured offsets. No updater is bundled. |

The printer and independent Box profiles share no vendor controller modules.
The screen can be omitted. Keep Moonraker available independently of the panel.
The separate [stock migration procedure](../docs/migration/MAINLINE-MIGRATION.md)
retains QIDI's mainboard bootloader and has a different deployment plan.

## Inspect an existing printer

Run these commands from the repository root or an extracted package's
`recipe/` directory using Python 3.10 or newer. The status client uses GET
requests to the Moonraker object list and query endpoints. It neither opens
the panel UART nor sends printer commands. Use only a trusted endpoint.

```sh
python -m unofficial status --url http://127.0.0.1:7125
python -m unofficial status --snapshot /path/to/private-query-response.json
```

The report contains printer telemetry, Box and lane status, and a count of
fields available for each panel page. For the drying page, `fields_by_box`
lists coverage separately for each online Box. A ready status describes the
observed host. It cannot confirm mechanical or thermal commissioning.
Screen previews do not detect the physical display. Keep
snapshots, device IDs and rendered configurations out of Git.

For an X-7 with Beacon proximity homing, the [capture command](printer/README.md#capture-a-beacon-configuration)
also compares the declared printer and Box pins against the independent
profiles. It can stage a private printer profile. Stock Box addresses,
macros and firmware stay out of that profile.

## Make an offline diagnostics directory

```sh
python -m unofficial prepare --out artifacts/diagnostics
python -m unofficial verify --out artifacts/diagnostics
```

For a Beacon-equipped build, use `--probe beacon` to omit the stock probe
inputs. For each independent Box, add `--device` with its exact USB by-id
path in physical order. `--environment` adds humidity and thermistors.
`--reader-probe` registers an explicit reader identification command and
loads `print_stats` for the idle check without enabling virtual SD printing.
Add [`--stationary-tags`](box/README.md#independent-spool-reader) to this probe only for isolated standard tag diagnostics. These options leave motion, heating and automatic insertion disabled.
Only add [`--air-test`](box/README.md#cold-fan-identification) to a separate
diagnostics directory for an isolated empty Box. It adds three active
fan outputs per Box and leaves the heater unassigned.

The output combines `printer.cfg`, its verified `printer/` profile, optional
`box.cfg` and a loopback-only `moonraker.conf`. Private `stack.json` records
the device order, options and a checksum of the printer profile. The directory
must be new. No files on a printer are installed or changed. For the earlier
two-UART-only check, use the separate [smoke test](configs/smoke-test-printer.cfg).

## Review a combined commissioning profile

First [render a printer commissioning profile](printer/README.md#review-the-commissioning-profile)
with the measured offsets, fan wiring and any [local calibration](printer/README.md#local-measurements).
Use its directory as the source. Keep the output outside that directory.
The following example assumes an independent Box and a local Moonraker
snapshot from the configuration under review.

```sh
python -m unofficial prepare --commission-from artifacts/plus4-stock \
  --device "$BOX_BY_ID" --environment --reader-probe --out artifacts/bench
python -m unofficial verify --out artifacts/bench
python -m unofficial status --stack artifacts/bench --snapshot "$SNAPSHOT"
```

This profile includes active motion and heater declarations. It leaves
`operations.cfg` commented out and omits Box drives, lights and automatic
insertion. The [stack verifier](stack.py) regenerates the expected files
and rejects extra, missing, linked or changed entries. It checks consistency
with local metadata. It cannot authenticate measurements or detect deliberate
replacement of the entire directory and metadata.

`status --stack` verifies the directory before reading any telemetry. Its
`stack` section lists missing and unexpected objects among the known printer
and Box components. `controller_mismatch` flags absent or conflicting MCU
constants on reported controllers. Use a complete query, since partial
snapshots appear to have missing components. Empty lists cannot confirm
physical device order, sensor polarity, calibration or readiness to print.

### Include the print layer for offline testing

Use a separate output directory. `--operations` requires a verified
commissioning profile with measured PID values for the extruder, bed and
any enabled chamber heater. It includes `printer/operations.cfg` once,
including virtual SD and [manual M600 pauses](printer/README.md#manual-filament-change).
Without this flag the print layer remains disabled. No files are installed.

```sh
python -m unofficial prepare --commission-from "$CALIBRATED_PROFILE" \
  --operations --device "$BOX_BY_ID" --environment --reader-probe \
  --runout-guard --out artifacts/operations-test
python -m unofficial verify --out artifacts/operations-test
```

The optional [Box guard](box/README.md#supervised-runout-pause) requires
`--operations` and at least one independent Box. It starts disarmed. A
manual lane confirmation enables supervision. Loss of the confirmed path
during a virtual SD print can request a native pause. No sensor event
will load filament or resume the print. The [2.1.3 screen session](screen/README.md#temperature-and-box-pages-on-213)
can show the selected Box's temperature and humidity when `--environment`
is enabled. Tab touches only select the data displayed.

The [optional panel controls](screen/README.md#paired-controls-on-213)
require both `prepare --operations --panel-controls` and an explicit
Klippy socket in the 2.1.3 session. The normal session only updates status.

### Check for stalled filament

To collect [encoder measurements](box/README.md#observe-encoder-gaps)
before choosing a limit, add `--observe-motion` to a guarded stack.
This records sampled gaps without pausing on distance alone.

The [encoder check](box/README.md#calibrated-encoder-stall-check) is off by
default. With a measured limit, it can request a pause even if the lane,
path and printer switches still show filament. For an offline rehearsal,
use the limit measured for your setup in millimetres.

```sh
python -m unofficial prepare --commission-from "$CALIBRATED_PROFILE" \
  --operations --device "$BOX_BY_ID" --runout-guard --indicators \
  --motion-distance "$MEASURED_LIMIT_MM" --out artifacts/motion-test
python -m unofficial verify --out artifacts/motion-test
```

This setting requires manual arming. The guard compares scheduled forward
extrusion with pulses from the armed Box. The first sample after start or
resume sets the baseline. Monitoring stops when the SD worker ends. Keep
the end macro that waits for queued travel. No physical threshold has been
validated. A stall requires inspection, a fresh encoder edge after motion
has settled, stable inputs and manual confirmation of the original lane.
Re-arming alone leaves the job paused.

### Check a slicer job and rehearse a tool change

A virtual SD job can pause for a manual change between mapped
Box lanes. To test a two-spool job with one independent Box, save the
following [tool map](box/README.md#map-slicer-tools-to-spools) privately
as `artifacts/tools.json`. Slot numbers start at zero, so these entries
refer to lanes A and D on the first Box.

```json
{
  "T0": {"slot": "slot0", "material": "PLA"},
  "T1": {"slot": "slot3", "material": "PLA", "color": "#2277AA"}
}
```

```sh
python -m unofficial prepare --commission-from "$CALIBRATED_PROFILE" \
  --operations --device "$BOX_BY_ID" --runout-guard --indicators \
  --tools artifacts/tools.json --out artifacts/manual-tools
python -m unofficial verify --out artifacts/manual-tools
python -m unofficial check-job --stack artifacts/manual-tools --gcode "$JOB_FILE"
```

The private stack records the input map. Only tool and slot names enter
`box.cfg` and the verification report. The [job check](printer/README.md#inspect-a-job-offline)
lists the first requested lane, counts and line numbers. It flags unmapped
requests, malformed changes and incompatible automation. It also checks
[heater and fan requests](printer/README.md#heater-and-fan-requests)
against the printer profile. For example, a positive `M141` target on a
sensor-only chamber reports `heater_target` and the offending line.
The check never executes or uploads the file. It cannot validate arbitrary
macros, physical temperatures, motion or the actual spool.

With the [supervised tool handler](box/README.md#supervised-slicer-tool-changes)
enabled, a job requires an operator-confirmed, mapped lane. A matching
request continues. A different mapped tool requests an `M600` pause.
The previous path must clear and the operator must re-arm the requested
lane before a separately confirmed resume. If the destination spool
disappears after preflight the print pauses for a refill. Ordinary runout recovery
keeps the same mapped lane. The handler never drives a Box motor.

In `status --stack`, `tool_mapping_matches` compares the host assignments
with the staged map. An absent or conflicting map suppresses the tool
prompt in the report. The [2.1.3 printing page](screen/README.md#manual-changes-on-the-213-printing-page)
can show the requested tool and physical lane while paused. The report
previews this text in `screen_preview["17"].pause_prompt_2_1_3` and
counts the profile's fields separately in `fields_2_1_3`. Always check
host status after a communication interruption.

During playback, `screen_preview["17"].next_change_2_1_3` shows the
predicted change when available. The live title gives refill warnings
priority. A verified empty lane needed by a later tool command
replaces the filename with a warning. The active tool stays visible.
`screen_preview["17"].refill_2_1_3` reports the warning separately and
suppresses it on a tool map mismatch. Wait for a confirmed pause and
verify the physical path before handling filament.

Page 17 can show `Check printer filament` on a confirmed pause with an
enabled empty switch, including on a printer without a Box. A latched
encoder stall can show `Check Box 1A motion` for the affected lane.
The screen clears stale print details as data disappears.

### Check the spools before starting

The basic `check-job` command is offline. To compare the job with Box
inputs, use either a saved Moonraker object query or a trusted Moonraker
origin. The optional live check uses GET requests for status only. The
job, tool labels and local paths stay on the checking computer.

```sh
python -m unofficial check-job --stack artifacts/manual-tools \
  --gcode "$JOB_FILE" --snapshot "$SNAPSHOT"
python -m unofficial check-job --stack artifacts/manual-tools \
  --gcode "$JOB_FILE" --url http://127.0.0.1:7125
```

Both forms require a verified mapped stack. The `supply` section lists
the required tools, missing tools and reasons for refusal. Check the
reported source. A saved sample describes only the moment of capture.
The check expects an idle printer, an enabled and occupied filament
switch, the configured Boxes online and exactly one occupied path on the
armed Box. The first requested tool must match the confirmed lane.
All other requested lanes must have a spool present. An unused mapped
lane can be empty. The check cannot identify the actual material or color.

If the sampled guard and the staged stack disagree on the encoder mode or limit,
the supply check reports `motion_distance_mismatch`. In `status --stack`,
`motion_distance_matches` is null when both omit monitoring. For a monitored
stack, the idle sample must include a valid encoder count for every Box,
an inactive monitor with zero advance and no lost lane. Matching settings
still require physical calibration.

The [native start check](printer/README.md#native-virtual-sd-preflight)
runs independently on the selected virtual SD file. Both `M23` followed
by `M24` and `SDCARD_PRINT_FILE` scan the file before the first command.
Klipper rewinds the same file, checks any configured guard and verifies
mapped lanes. Omit tool selections such as `T0` from unmapped jobs.
Keep the file unchanged during scanning and playback. The resume handler
checks the original open file again before restoring positions. A changed
file leaves the job paused for cancellation.

On a confirmed 2.1.3 panel, the active tool and lane precede the filename,
for example `T0 Box 1A - job.gcode`. A printer with a passive chamber probe
shows a blank chamber target on page 17 and zero on numeric page 35.
The combined status report
shows just the label in `screen_preview["17"].active_tool_2_1_3`.
The optional [Box indicators](box/README.md#automatic-lane-indicators)
use white for the confirmed lane and red for a requested or lost lane.
Omit `--indicators` to leave those outputs unconfigured. Neither a light
nor a panel message establishes that the printer has stopped.

## Build and simulate

The Docker build runs the unit tests, cross-compiles the firmware and ARM64
helper, checks the Debian package, then runs the packaged Klippy in file-output
mode with networking disabled. The final stage exports only three files.
From a clean checkout at the repository root, choose a fresh output path.

```sh
docker buildx build --platform linux/amd64 -f unofficial/Dockerfile \
  --output type=local,dest=artifacts/unofficial/0.1.0-alpha.18 .
```

Alternatively, on x86-64 Ubuntu 24.04 with network access to GitHub, use
the following commands. Install [test dependencies](../requirements-test.txt)
in a virtual environment for `python -m pytest -q unofficial/tests`.

```sh
sudo apt-get update
sudo apt-get install --no-install-recommends \
  ca-certificates git make gcc-arm-none-eabi binutils-arm-none-eabi libnewlib-arm-none-eabi \
  gcc-aarch64-linux-gnu libc6-dev-arm64-cross dpkg-dev gcc libc6-dev python3 \
  python3-serial python3-greenlet python3-cffi python3-jinja2 python3-can python3-numpy python3-yaml
python3 -m unofficial.plus4_firmware build
python3 -m unofficial.plus4_firmware verify
cd artifacts/unofficial/0.1.0-alpha.18
sha256sum -c SHA256SUMS
dpkg-deb --contents plus4-unofficial-0.1.0-alpha.18-arm64.deb
dpkg-deb -x plus4-unofficial-0.1.0-alpha.18-arm64.deb stack
cd stack/usr/share/plus4-unofficial/recipe
/usr/bin/python3 -B -m unofficial.simulate ..
```

The builder refuses to replace an existing directory. For separate builds,
pass the same `--out DIRECTORY` to `build` and `verify`. The three files are
the Debian package, `manifest.json` and `SHA256SUMS`. The manifest records
source commits and per-file hashes. Verify using the same checkout or the
corresponding extracted recipe.

[The simulator](simulate.py) rebuilds the Klipper helper for the build host
in a temporary directory and uses the three protocol dictionaries from the
actual cross-build. It imports the Beacon host extension and exercises
diagnostics, one and four Boxes with reader probes, the stock printer
profile, operations with the modified fan and guarded Box extras, and
synthetically calibrated virtual SD jobs with one and four Boxes. A [temporary test extra](sim_snapshot.py)
reads Klippy status in file mode and injects simulated switch inputs.
The screen session processes ready, sleep and wake events using this status.
An opt-in panel test initializes on ready and sends a speed reduction and
immediate pause through a private Unix socket to Klipper. It verifies both
the applied factor and stopped SD position. The simulator also
loads a synthetic proximity model in the pinned Beacon extension and
checks inverse distance conversions. The cold Box test decodes MCU
packets for the selected fan, off transition and duration limit.
The file-only test also decodes the step packets for a change between
two Box lanes, a [synthetic service route](printer/README.md#service-geometry)
and a fixed purge. It checks the heater and fan sequence of a
[dryer replay](box/README.md#dryer-replay) through cooldown. No generated
profile connects these operations to a physical device.

The simulator checks Box 4 climate selection, maps T1 to lane D and
verifies that tool selection does not imply a load. Separate virtual SD
jobs test the M600 pause, loss of a supervised lane and the printer's own
filament switch without a Box. A stall test advances the file-mode clock
over generated extruder steps. It checks an encoder edge, retraction and
re-prime, a single native pause, the screen warning and recovery without
resuming. Replaying the same motion in observation mode checks the
recorded gap while the file continues. A four-Box job
requests `T0`, `T1`, `T1`, `T2` and `T0`. The simulator checks the exact file
positions at both pauses, direct resume refusal, the 2.1.3 prompts
through path release, sensor stabilization and manual re-arming,
confirmed resume, removal of both parked spools, `M73` progress and time,
the warning and red LED for T2 ahead of T0, the paused refill prompt and
two-touch cancellation through the panel socket. A separate paused
job checks refusal after a file edit. The simulator supplies synthetic homing and
hotend state for the resume check. A separate one-Box print exercises
`M23` and `M24` with passive chamber telemetry. Four rejected jobs check
that a missing spool, incorrect first tool, incompatible chamber target
or unsupported fan port on a printer without a Box stops playback at byte zero.
The simulator decodes the Box output packets with the packaged protocol
dictionary to check which lane lights received commands. It treats unknown
commands as failures and verifies the fan state before and after print end.
The test extra stays outside the packaged Klippy host.
No serial port is used. File-output tests cover configuration
and command generation. They cannot establish sensor polarity, real clock
timing, MCU recovery, probe compatibility or physical safety.

## Package and publication

Under `/usr/share/plus4-unofficial/` the package contains the following.

- `firmware/` holds three Klipper applications, three Katapult bootloaders and
  three Klipper protocol dictionaries. Mainboard and Box use different
  transports despite sharing the same MCU family and flash offset. The builder
  compares each Klipper image's embedded protocol data with the dictionary
  used in simulation. It also checks the MCU identifier and presence or
  absence of Katapult's USB descriptor before accepting each bootloader.
- `host/` holds Klippy with its ARM64 helper, Beacon and Box extras, and
  Moonraker. Runtime dependencies are separate.
- `sources/` holds the pinned [Klipper](https://github.com/Klipper3d/klipper),
  [Moonraker](https://github.com/Arksine/moonraker) and
  [Katapult](https://github.com/Arksine/katapult) source archives and only
  the host module and license from [Beacon](https://github.com/beacon3d/beacon_klipper).
- `recipe/` holds the independent builder, profiles, screen bridge and Box
  modules in their repository layout along with the project license and notice.

The [workflow](../.github/workflows/plus4-firmware.yml) builds on pull
requests, pushes to `main` and manual runs. It uploads the supervised host ZIP and its SHA256SUMS as an Actions artifact. Only a matching version tag such as
`plus4-v0.1.0-alpha.18` publishes a GitHub prerelease.
