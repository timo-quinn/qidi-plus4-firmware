# Supervised Plus4 service handover

This experimental companion to the alpha.17 ARM64 host ZIP exercises a
temporary switch from the stock service stack to diagnostic Klippy.
The [file-only trial](../REMOTE.md) remains the first test. Handover
disconnects the stock screen client, API and Klippy and opens the real
mainboard, toolhead and Box transports. The diagnostic configuration
omits printing and heater controls. The candidate has a private input
pipe without a G-code producer and no API socket. It does not flash the
controllers, install a panel resource or change service enablement.

**Keep it on an isolated bench.** Connecting Klippy can change controller
state, including pin configuration and resets. Host recovery cannot
guarantee controller recovery. Boot, power loss, physical safety,
serial timing and controller compatibility still need attended tests.
Have a separate local recovery path. Do not queue work or allow other
clients to start jobs or manage services during the test.

## Assemble offline

From the source root on Linux, use an independently verified alpha.17
host ZIP and a new output path. Use the ZIP digest, not a package digest.

```sh
python3 -m unofficial.handover.provision \
  --bundle "$HOST_ZIP" --sha256 "$TRUSTED_SHA256" \
  --out artifacts/bench/plus4-handover
```

This only creates files. It checks archive members, the digest and the
bundled receiver, retains the ZIP and adds the readiness extra to the
extracted tree. Review the service and companion scripts separately.
The ZIP digest does not authenticate these additions.

An administrator would need to provision the complete tree under
`/usr/local/lib/plus4-handover` as root, keeping modes and timestamps,
with no links or group or other write access. The system manager must
load the supplied static `plus4-handover.service` from
`/etc/systemd/system/` without overrides. Reload after placement and
leave the unit disabled. Keep this tree independent of the user-writable
trial. No client command installs it or sets up privilege escalation.
Grant only the fixed coordinator actions below to a trusted operator.
Never grant general Python, shell or systemctl privileges for this test.

## Operating contract

The target must be a saved stock ARM64 Plus4 on SOC 2.1.3, with stock
Klippy running as `mks`, local Moonraker on 7125, the expected UART pair
and one retained 1.1.1 Box. The host needs Python 3.7 or later, systemd
with notification, watchdog and invocation ID support and an SSH account
with noninteractive access to the reviewed coordinator. `hlab` calls
`sudo -n /usr/bin/python3 -I -B /usr/local/lib/plus4-handover/control.py`
with `handover` and the lowercase digest, `handover-status` or `restore`.
The unit alone runs the internal prepare and recovery hooks.

```sh
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial handover bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial restore bench16 --yes
```

1. Require stock Klipper and Moonraker, a ready idle printer, no active
   or paused job and every heater off with a reading above 0 and below
   45 °C. Verify device identities and exclusive ownership by stock Klippy.
2. Record the initially active services and systemd invocation under
   `/run/plus4-recovery` before interruption. Install temporary systemd
   conditions to block stock restarts. Stop active `QIDILink-client`
   and `makerbase-client` services, then Moonraker. Check idle again
   through the stock Klippy [API socket](https://www.klipper3d.org/API_Server.html)
   before stopping Klipper. Require all ports free.
3. Run packaged Klippy as `mks`. Require matching controller reports
   and an active reactor for readiness. The coordinator checks that
   the same main process owns all three ports before confirming
   `diagnostics`. Allow 90 seconds for startup including preparation,
   then 120 seconds of runtime with a 15-second watchdog.
4. On startup failure, shutdown, watchdog expiry, runtime expiry or
   explicit stop, [systemd](https://manpages.debian.org/buster/systemd/systemd.service.5.en.html)
   runs `ExecStopPost` locally. Loss of SSH leaves this deadline in place.
   Release the guards and start missing members of the recorded set in
   reverse stop order. Verify the set, health and controller ownership
   before clearing the recovery record. Stock startup scripts may have
   side effects such as time synchronization and filesystem resize tasks.

A failed command leaves the result uncertain. Inspect `handover-status`
and `journalctl -u plus4-handover.service`. Keep the runtime record and
guards intact. `restore` can retry incomplete recovery even if Moonraker
is down. The recovery hook has a 165-second budget within the systemd
stop timeout. If the host cannot prove recovery, stop testing and use
local recovery. Runtime records and guards disappear on reboot.
A `stock` result verifies host services and controller ownership at the
time of the check. Confirm the screen, Box and printer separately.

## Persistent diagnostic activation

Persistent mode keeps the same diagnostic configuration, private input,
controller checks, startup deadline and watchdog. It removes the two-minute
runtime limit for the resident unit. Stock Moonraker, the display client and
printing remain unavailable while the resident unit owns the controllers.
This is a supervised development mode. It cannot operate the printer for
daily use. Keep an independent local way to recover the host and controllers.

### Administrator prerequisites

The offline output includes `resident.py`, two additional service units
and the initramfs scripts. The companion must be provisioned as a
consistent set. Replacing only the Python files on an older bench is
unsupported.

- Keep stock services enabled and keep `plus4-resident.service` static.
  Put both extra unit files unchanged under `/etc/systemd/system/`. Only
  `plus4-boot.service` needs enabling for recovery at multi-user boot.
  Neither operation changes the installed stock units or bootloader.
- Provide a real, root-owned mode 0700 directory at
  `/var/lib/plus4-handover` on the persistent journaled ext4 root device.
  The parent and directory must already be durable. Overlays, separate
  state volumes and volatile filesystems are outside this setup.
- A reviewed initramfs-tools image needs `initramfs-hook.sh` as an
  executable build hook and `premount.sh` as an executable
  `scripts/local-premount` script, for example under the names
  `hooks/plus4-tools` and `scripts/local-premount/plus4-proof` in
  `/etc/initramfs-tools/`. Keep scripts root-owned. The environment must
  expose the unmounted block device as `ROOT`, preserve `/run` across
  root switch and run the check **before** filesystem repair, journal
  replay or mount. No image or boot files are installed by this project.
  Verify the boot path on a spare host before enabling promotion.
- The [pre-mount step](https://manpages.debian.org/bookworm/initramfs-tools-core/initramfs-tools.7.en.html)
  uses `dumpe2fs` to reject a missing journal, unclean filesystem or
  [pending recovery](https://www.kernel.org/doc/html/latest/filesystems/ext4/super.html).
  It writes a root-only witness binding the kernel boot ID to the device.
  The coordinator checks both against the current boot and state directory.
  Missing evidence prevents automatic resume and new promotion.
- Permit the same fixed administrator entry point with `promote` and
  the trusted ZIP digest. Never delegate internal boot or unit hooks.

### Operator sequence

On an isolated, attended bench complete a timed handover and explicitly
restore it before its deadline. A successful trial and verified stock
restoration qualify one promotion on this boot for the same digest,
Box device and service set. A file-only test cannot qualify promotion.

```sh
hlab printer firmware unofficial handover bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial restore bench16 --yes
hlab printer firmware unofficial promote bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial restore bench16 --yes
```

A `resident` receipt requires systemd readiness and exclusive controller
ownership. Explicit restore persists revocation before stopping the
candidate. The same restore command also retries failed recovery. A
missing receipt means the state is unknown. Reconnect and inspect status
before doing anything else.

### Recovery after interruption

Before any resident takeover, the coordinator writes the active stock set,
Box path, archive digest, kernel boot ID and service invocation to
`/var/lib/plus4-handover/intent.json`. It flushes the file, replaces it
atomically and flushes the directory. An interruption in `starting`,
`running` or `recovering` selects stock at the next boot. A successful
service exit during an orderly manager shutdown can mark `clean`.
The next boot consumes this permission before verifying stock recovery.
Only `clean` plus the independent pre-mount witness allows a single new
attempt. The host rechecks the archive, controller and idle guards.
An interrupted recovery or failed start never requests another attempt.

Inspect `journalctl -u plus4-boot -u plus4-resident -u plus4-handover`
and preserve both the persistent record and runtime evidence if stock
cannot be confirmed. Corruption, damaged storage, a missing recovery
unit, a controller that needs reset or power loss during a physical
operation can require local intervention. The mechanism assumes storage
honours flushes. It cannot repair an unbootable host.

## Reproduce the isolated service tests

```sh
python3 -m pytest -q unofficial/tests/test_handover.py
docker buildx build --platform linux/amd64 --output type=cacheonly \
  -f unofficial/handover/bench.Dockerfile unofficial
```

The Docker build downloads Ubuntu tools and boots a networkless x86-64
QEMU guest with real systemd, synthetic stock units and a notification
process. It substitutes hardware, archive and printer health checks and
shortens deadlines. Cases cover manual and repeated restore, blocked
stock restart, failed stock restart with retry, late activity, startup
failure and timeout, watchdog, runtime expiry and client loss. The guest
does not exercise the printer's kernel, serial devices or stock services.

The separate launcher check needs a local alpha.17 host ZIP and its
`SHA256SUMS` file in the archive directory. Use only a trusted build.
From the repository root run the following command.

```sh
docker buildx build --platform linux/amd64 --output type=cacheonly \
  --build-context archive=artifacts/unofficial/host-alpha.17 \
  -f unofficial/handover/arm64.Dockerfile .
```

This verifies the provisioned tree, invokes the ARM64 runtime under QEMU
as an unprivileged user, loads the Klippy extra and intercepts the first
serial connection. It cannot measure actual hardware startup time or
prove that a controller accepts the diagnostic configuration.

## Reproduce the power-cycle tests

```sh
docker buildx build --platform linux/amd64 --output type=cacheonly \
  -f unofficial/handover/power.Dockerfile unofficial
```

The isolated guest uses real systemd and a disposable ext4 disk for
the recovery record. The test invokes the pre-mount script on that
disk before mounting it. It substitutes the printer processes and
device, archive and health checks as in the service tests above.

The first boot qualifies and promotes the resident unit and shuts down.
A second boot resumes automatically. The harness kills the emulator
while the service runs and checks that the next boot stays on stock.
It repeats from the clean disk snapshot with a cut after the clean
marker and before unmount, then tests explicit revocation and repeated
restore. No real block device is passed to QEMU. These tests exercise
the recovery protocol independently of the printer's initramfs,
flash storage, controller firmware and electrical behaviour.
