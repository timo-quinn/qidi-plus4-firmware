# Plus4 Unofficial 0.1.0-alpha.18

This experimental ARM64 host release targets a stock X-7 V1.0 Plus4 on SOC
2.1.3. It keeps the existing Linux installation, controller firmware, Beacon
and screen resources. The ZIP contains the independent runtime, supervisor,
print stack, panel and Box support, client tools, systemd units and recovery
hooks. No vendor binaries or device identities are supplied. The Debian build
is an intermediate for development. Do not install it on the printer.

## Before installation

Use an isolated, attended bench with independent access to power and recovery.
Back up the host and boot media. Physical UART, thermal, mechanical, bootloader
and recovery behaviour remain unverified. Keep the printer idle and cold.
Use a saved stock Plus4 name, local Moonraker on port 7125, a pinned SSH host
key and a non-root account with existing noninteractive administrator access.
Installation runs the authenticated release as root. Never grant blanket
Python or systemctl privileges to enable this. Verify the release digest
through a trusted channel before using it. A checksum beside a download
alone does not authenticate the publisher.

Requires systemd, Python 3.7+, initramfs-tools and an ext4 root with a journal.
The initramfs must actually be loaded and /var/lib must be on that root.
Check available space for the ZIP, extracted tree, temporary copy and boot
image. Use a new installation. A conflicting supervisor, modified service
or different release needs administrator reconciliation. Repeating the same
install can finish interrupted file publication. Stock services stay enabled.

## Install and qualify

Use the matching hlab with the following shell variables set. PRINTER is
the saved bench name and SHA is the trusted lowercase SHA-256.

```sh
ZIP=plus4-host-0.1.0-alpha.18-arm64.zip
hlab printer firmware unofficial install "$PRINTER" --bundle "$ZIP" --sha256 "$SHA" --prepare-boot --yes
```

Omit --prepare-boot to leave the current boot image alone. The hooks are
installed either way. For root=UUID= boots the second local-premount
script needs wait_for_udev and resolve_device in /scripts/functions.
An unresolved root leaves promotion blocked. The flag runs update-initramfs for the running kernel.
Only the stock-first recovery unit is enabled. The installer never reboots.
Verify the boot image and perform a controlled clean reboot before activation.
The coordinator requires fresh pre-mount evidence for this boot and device.
Do not create a witness by hand. Missing evidence leaves the printer on stock.

```sh
hlab printer firmware unofficial permanent "$PRINTER" --sha256 "$SHA" --yes
hlab printer firmware unofficial handover-status "$PRINTER"
hlab printer firmware unofficial restore "$PRINTER" --yes
```

Without a profile the default is resident diagnostics with a Box attached.
This takes over the real controllers and stops stock services. Printing and
heaters stay disabled. The timed trial must acquire exclusive ownership and
restore healthy stock services before promotion. A clean idle shutdown can
qualify the next clean boot. Startup failure, watchdog loss, a crash or an
unclean boot trigger stock recovery independently of SSH. Recovery failures
retain evidence for intervention. No job automatically restarts. After a
lost connection inspect handover-status and the system journal before retrying.
Use restore when idle to revoke ownership and verify stock recovery.
The file-only rollback command applies only to the separate staging trial.

During `permanent`, stock Klipper can briefly report activity after its
first ready response. The installed coordinator waits up to 60 seconds
after recovery for three consecutive cold, idle checks three seconds apart.
Leave the printer idle during this step. The same command then promotes
the verified release. A job, pause, heater activity or failed final check
blocks promotion. Inspect `handover-status` and the journal before starting
a fresh trial. This behavior requires the updated firmware ZIP on the host.

## Commissioned printing

Before the first install, generate a private commission.json with the matching
[commissioning procedure](handover/README.md) and this ZIP's digest.
Use actual calibration and the exact machine ID and controller inventory.
Use --no-box during commissioning for a printer with no Box. Never reuse a
manifest from a different release. A profile is a small per-machine input,
not another firmware download. Keep it outside the public repository.
Set PROFILE_SHA to its independently trusted lowercase SHA-256.

```sh
hlab printer firmware unofficial install "$PRINTER" --bundle "$ZIP" --sha256 "$SHA" --profile commission.json --profile-sha256 "$PROFILE_SHA" --prepare-boot --yes
# Verify the boot image and perform the clean reboot described above.
hlab printer firmware unofficial permanent "$PRINTER" --sha256 "$SHA" --profile-sha256 "$PROFILE_SHA" --yes
hlab printer firmware unofficial handover-status "$PRINTER"
```

Expect print-service. The supervisor verifies the profile and device again
before startup. Use the private printctl client described in the commissioning
guide. Panel, feed, cutting, purge and recovery capabilities depend on explicit
commissioning. The [slicer bridge](handover/SLICER.md) and optional network
integrations remain opt-in and require their own local credentials. Installation
does not expose a network listener or copy stock credentials.
