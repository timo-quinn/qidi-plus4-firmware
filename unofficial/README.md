# Plus4 Unofficial 0.1.0-alpha.3

[Printer](printer/README.md) · [Screen](screen/README.md) · [Box](box/README.md) · [Board settings](configs/README.md) · [Builder](plus4_firmware.py)

**For development and inspection only. Do not install or flash this alpha.**
The X-7 V1.0 ARM64 package builds from upstream source without a QIDI firmware
download, compiled vendor module, printer backup or saved calibration. It has
no operating system, installation scripts, automatic service activation or
flasher. Physical boot, recovery and printing remain unverified.

## What works and what still needs hardware

| Component | Implemented | Remaining limits |
| --- | --- | --- |
| [Printer](printer/README.md) | Sensor-only diagnostics, stock or Beacon probe profiles, dual Z and CoreXY configuration, thermal and fan controls, guarded print macros | Machine-specific calibration, probe switching, cutter, wipe and purge travel require commissioning. Operations are disabled by default. |
| [Screen](screen/README.md) | Original TJC protocol implementation, six page previews, touch decoding, version checks, continuous status on an exclusive bench UART | The panel needs its resident UI. There is no TFT image or independent on-panel OS. Touch events do not command the printer. |
| [Box](box/README.md) | USB Klipper target, four polled lanes per Box, encoder and path inputs, climate telemetry, optional LEDs, reader identification and unloaded drive checks | Material transport, tool changes and runout recovery run in simulation. The native build cannot yet decode spool tags or control dryer heat. |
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
fields that can be rendered for each panel page. A ready status describes the
observed host, not whether the mechanics or thermal protections have passed
commissioning. Screen previews do not detect the physical display. Keep
snapshots, device IDs and rendered configurations out of Git.

## Make an offline diagnostics directory

```sh
python -m unofficial prepare --out artifacts/diagnostics
python -m unofficial.printer verify --out artifacts/diagnostics/printer
```

For a Beacon-equipped build, use `--probe beacon` to omit the stock probe
inputs. For each independent Box, add `--device` with its exact USB by-id
path in physical order. `--environment` adds humidity and thermistors.
`--reader-probe` registers an explicit reader identification command and
loads `print_stats` for the idle check without enabling virtual SD printing.
These options leave motion, heating and automatic insertion disabled.

The output combines `printer.cfg`, its verified `printer/` profile, optional
`box.cfg` and a loopback-only `moonraker.conf`. The directory must be new.
No files on a printer are installed or changed. For the earlier two-UART-only
check, use the separate [smoke test](configs/smoke-test-printer.cfg).

## Build and simulate

The Docker build runs the unit tests, cross-compiles the firmware and ARM64
helper, checks the Debian package, then runs the packaged Klippy in file-output
mode with networking disabled. The final stage exports only three files.
From a clean checkout at the repository root, choose a fresh output path.

```sh
docker buildx build --platform linux/amd64 -f unofficial/Dockerfile \
  --output type=local,dest=artifacts/unofficial/0.1.0-alpha.3 .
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
cd artifacts/unofficial/0.1.0-alpha.3
sha256sum -c SHA256SUMS
dpkg-deb --contents plus4-unofficial-0.1.0-alpha.3-arm64.deb
dpkg-deb -x plus4-unofficial-0.1.0-alpha.3-arm64.deb stack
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
profile, and operations with the modified fan and guarded Box extras.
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
requests, pushes to `main` and manual runs. It uploads the three verified
files as an Actions artifact. Only a matching version tag such as
`plus4-v0.1.0-alpha.3` publishes a GitHub prerelease.
