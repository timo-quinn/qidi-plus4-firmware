# Remote installation with retained controllers

For the consolidated alpha.18 release, start with [the hlab installation guide](INSTALL.md).

## Inactive staging and file-only trials

The first step toward a remote host installation is **inactive staging**.
Only the explicit `stage` action writes a bundle. The existing system,
configuration, controllers, Beacon and display stay in service. Nothing
selects this copy at boot. A separate explicit native command can start
a bounded, file-only service. Live handover requires the separate install and permanent commands.

### Build and rehearse offline

Start with a [verified independent release](README.md#build-and-simulate)
built from this checkout. Use a private Docker builder and a fresh output
directory. From the repository root run

```sh
docker buildx build --platform linux/amd64 -f unofficial/remote.Dockerfile \
  --output type=local,dest=artifacts/unofficial/host-alpha.18 \
  artifacts/unofficial/0.1.0-alpha.18
(cd artifacts/unofficial/host-alpha.18 && sha256sum -c SHA256SUMS)
```

The additional [build](remote.Dockerfile) downloads ARM64 dependencies
from Ubuntu Noble. Archive versions can change. Keep the resulting ZIP and
its trusted digest together in private build records. The release workflow publishes the host ZIP and its checksum together. The [packer](remote_bundle.py)
includes independent Klippy, the recipe, licensing files and an isolated
Python 3.12 runtime. Three dictionaries from this independent build are
included for replay. It excludes flash images, vendor dictionaries,
Moonraker server code and printer captures. It rehearses staging twice in
a temporary home, then runs the staged loader, Python, helper and retained
diagnostics renderer under QEMU with networking disabled. The final check
waits for Klippy readiness over a private notification socket and checks all
three packet files. It simulates a separate parent device namespace.

For local profile review, the example device below is synthetic.

```sh
python3 -m unofficial prepare --probe beacon --retained-box --environment \
  --device /dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00 \
  --out artifacts/unofficial/retained-diag
```

This opt-in accepts only retained devices, polling and optional climate
sensors. It refuses commissioning, reader probes, fan tests and operations.
The regular combined profile still expects independently built Box firmware.
The packaged simulator uses a synthetic USB identity and independent
dictionaries. Neither that simulation nor the historical trials below
establish safe live control.

### Remote commands for an authorized bench

Run the [firmware CLI](remote.py) on the workstation with Python 3.10+,
`hlab` and OpenSSH. The example assumes a saved printer called `bench16`.
The optional `--config PATH` selects a different hlab inventory. Both
commands contact the target. Only use them after arranging bench access.

```sh
python3 -m unofficial.remote check bench16
python3 -m unofficial.remote stage bench16 \
  --bundle artifacts/unofficial/host-alpha.18/plus4-host-0.1.0-alpha.18-arm64.zip \
  --sha256 "$TRUSTED_SHA256"
```

Supply the 64 lowercase hexadecimal digits from the trusted build. A digest
from an untrusted download cannot establish provenance. The firmware CLI
calls `hlab printer printers NAME -o json` for one exact stock `plus4` entry,
then checks the matching `hlab printer status NAME -o json` snapshot for
readiness, idle state and heater requests before opening SSH with the saved
account, host, port and optional key. Use a known
host key, non-root account, and local Moonraker port. Groups, wildcard
selectors, password prompts and custom Moonraker URLs are unsupported.

The [receiver](remote_agent.py) runs from stdin with system Python 3.7+.
It checks the Plus4 marker, ARM64 architecture, SOC 2.1.3, 512 MiB free in
the home filesystem, and local Moonraker status. The sole privileged command
is `sudo -n /bin/cat -- /root/xindi/version` to read the SOC version.
An unavailable version file or loopback API blocks staging. Klipper must
be ready and idle, with no active or paused job and all heater targets zero.
The supported inventory is the measured pair of 500000 baud UART controllers
and exactly one retained USB Box. The receiver checks their versions, chips,
clocks, PWM ranges and configured paths. It does not open serial devices,
run G-code or verify panel resources. `eligible` means eligible to stage only.

The workstation and receiver check the ZIP digest. The receiver restricts
paths and sizes, rejects links, verifies the extracted files and rechecks
preflight before renaming the private directory into place. It assigns fixed
Klippy timestamps so the packaged helper stays newer than its sources and
Klipper can load it without invoking a compiler. The destination
is `.plus4-unofficial/0.1.0-alpha.18` under the SSH user's home. A matching
repeat reports `unchanged`. Differences block replacement. After a lost
connection, repeat with the same trusted ZIP to check the result. An
interrupted transfer may leave temporary files. Inspect them separately.
To discard a staged copy, verify the exact inactive directory and remove
only that version after confirming the trial is inactive.

## Temporary service trial

Use a matching native `hlab` build with the following commands from the
firmware checkout. These examples are for an authorized, idle bench.
They use a saved inventory entry, strict SSH and the reviewed receiver.
The Go client checks the receiver digest before sending it. Provide the
same trusted host ZIP for staging and activation.

```sh
bundle=artifacts/unofficial/host-alpha.18/plus4-host-0.1.0-alpha.18-arm64.zip
hlab printer firmware unofficial check bench16
hlab printer firmware unofficial stage bench16 --bundle "$bundle" --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial activate bench16 --bundle "$bundle" --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial status bench16
hlab printer firmware unofficial rollback bench16 --yes
```

Activation requires an existing byte-matched tree, another idle check and a
working systemd user manager with private devices. Older user managers may
lack the required isolation. Stop on refusal. Never weaken isolation or run
as root. The trial starts a separate Klippy with no command producer, sockets
for printer clients or physical serial transport. It uses synthetic devices,
an anonymous input pipe and three packet files under the unit's private
runtime directory. Readiness comes from Klippy's ready callback. There are
no live sensor readings. The receiver checks the transient unit identity
against a random private record and serializes control requests.

The [service manager](https://manpages.debian.org/buster/systemd/systemd.service.5.en.html)
bounds startup to 45 seconds, runtime after readiness to 120 seconds
and stop time to 5 seconds. On startup failure the receiver attempts an
immediate stop. After a disconnect the manager still owns the deadline.
Automatic rollback ends the diagnostics process and discards the ephemeral
runtime directory. The inactive bundle and last trial ID stay in place.
Stock services and boot settings never change. This does not qualify
rollback of a live printer service replacement.

Status and explicit rollback need SSH and the matching receiver, even if
Moonraker is unavailable. Rollback can be repeated. A transport failure,
unrecognized unit or manager error leaves the state unconfirmed. Recheck
status before retrying. Keep the private trial record intact. Verify the
manager, actual expiry and device isolation on a bench before relying on them.

## Alpha.15 feasibility study

Investigated 1 January 2027 using Plus4 Unofficial 0.1.0-alpha.15, commit [920ab23](https://github.com/timo-quinn/qidi-plus4-firmware/commit/920ab23). These results describe the alpha.15 baseline.

## Decision

Prioritize a reversible **host-only** option in hlab. Retain the existing OS, MCU applications, screen UI and Beacon. Build and distribute only the independent host code and dependencies. A retained-controller option still depends on the device firmware already on the printer. Keep the fully independent controller installation separate.

Do not activate alpha.15 on a production printer. There is no tested service handover or rollback yet. Physical commissioning remains necessary.

## How I checked

- Read the firmware repository, hlab inventory, Moonraker status and selected settings, installed Python and glibc versions, and Klippy startup log lines. No service stop, UART access, G-code or changes on the printer.
- Extracted the embedded Klipper protocol dictionaries locally from archived mainboard, toolhead and Box flash images. The mainboard and toolhead dumps match across the two archived releases. The three version strings match the running 2.1.3 installation. The message counts including the two identify messages also match (124, 112 and 129 respectively). The comparison used archived images.
- Used the packaged host with those dictionaries as file-output targets. Only synthetic settings, sensor events and files were used. The dictionaries provide wire formats. They do not emulate the controller's responses, timing, electronics or recovery behavior. See [Klipper's protocol description](https://www.klipper3d.org/Protocol.html#data-dictionary).

## Results

| Test | Observed |
| --- | --- |
| Baseline diagnostics | Two simulated UART controllers passed. The pinned Klipper includes compatibility handling for older ADC and bus formats. |
| Toolhead ADXL345 selected | Reproducible command format mismatch. The retained firmware expects a clock field that the pinned host does not send. |
| Same simulated printer profile excluding ADXL345 | Passed. The file-output stock profile uses a synthetic stock probe. The live Beacon was outside this test. |
| Beacon alternative | The live log reports Rev H, version 2.1.0, BEACON_HAS_ACCEL=1 and accelerometer activation. The existing resonance tester selects adxl345. Alpha.15 can select Beacon instead. Validate axis mapping and the signal before using it. [Beacon accelerometer instructions](https://docs.beacon3d.com/accel/). |
| Retained Box device profile | Standalone configuration loaded with polling, environment sensors, and the optional retained FM17550 protocol. No physical tag read. |
| Panel and supervised changes | The synthetic panel pause, runout, encoder stall and multi-Box transfer/cancel scenarios passed with the stock dictionaries and ADXL345 omitted. The combined tests use synthetic independent Box identities. They establish packet compatibility for those scenarios only. In alpha.15 the combined renderer, guard and indicators require the independent device type. |
| Host | The printer has Python 3.7.3 and glibc 2.28. The recipe requires Python 3.10+ and the packaged ARM64 helper references GLIBC_2.34. Around 16 GiB free on root at inspection. An isolated runtime avoids replacing system libraries. |

## Isolated ARM64 trial

The local test image unpacked an approximately 89 MiB ARM64 Python 3.12 userspace and dependencies under a separate directory, then used its loader with the unmodified packaged ARM64 helper under QEMU. No OS or system library on the printer was replaced. This used Docker as a test bench only. Running Docker on the printer is not a prerequisite.

| File-output startup | Toolhead bytes | Mainboard bytes | Box bytes |
| --- | ---: | ---: | ---: |
| Beacon-mode diagnostics, probe excluded | 102 | 187 | 342 |
| Commission profile, synthetic stock probe, operations included, ADXL345 omitted | 290 | 1,195 | 342 |

Both exited successfully. The host imported the Beacon module, NumPy, serial, greenlet and Jinja2. Each profile included a synthetic retained Box identity, polling, environment and retained RFID configuration. The AHT2X driver logged empty replies and a reset attempt because the file transport supplies no humidity bytes. Sensor data, tag reading, a live Beacon link, motion and real-time latency remain unproven. Service startup on the target OS remains untested.

## Implementation sequence

1. Have hlab inventory the running versions, device paths, calibration, free space and services. Use an explicit retained-controller profile. Reject unknown assignments and start without accelerometer, heating, motion or tool automation.
2. Stage a separately versioned ARM64 runtime and the host code, verify the hashes and run file-only checks. Keep the current system services and boot files intact. The trial runtime covers Klippy only. Moonraker, screen, watchdog and service packaging need separate work.
3. Test a timed rollback on an isolated bench before live handover. Ensure exclusive UART and USB ownership, restore the previous services on failure and require explicit acceptance before making any change persistent. A controller stuck in a fault or a lost host can still require local recovery.
4. Validate actual controller connections, restart behavior, sensor polarity, thermal limits, probe model and motion independently. Commission retained Box features one at a time. Do not use an identity substitution on a printer. Keep the panel's installed UI and test the bridge with controls disabled first.

## Fully independent boards

The investigation found no demonstrated remote first installation for the stock toolhead. Its saved flash starts with the application at offset zero and the command dictionary does not advertise a bootloader request. This does not prove every possible hardware route is impossible. [FreeDi's current installation guide](https://freedi-wiki.github.io/pages/v3/first-start/) also describes one-time ST-Link access for Plus4. Its [board guide](https://freedi-wiki.github.io/pages/v3/mainboard-toolhead-firmware/) describes initial microSD setup and subsequent serial updates. That alternative uses a different flash layout. Do not interchange images with alpha.15.
