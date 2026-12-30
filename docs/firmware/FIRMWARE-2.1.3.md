# QIDI Plus4 firmware 2.1.3 compared with 2.1.1

[Firmware research](README.md) · [Hashes and comparison evidence](../../analysis/firmware/2.1.3/comparison.json)

QIDI released 2.1.3 on 3 December 2026 and lists improved IoT connectivity as
the change. The USB package adds a DHCP-driven DNS policy, expands the host
network diagnostics, changes device reporting and account handling, and
changes how Moonraker publishes MQTT status. It also
replaces the compiled host-side Box controller. The bundled Box MCU image is
byte-identical to 2.1.1, and the screen payload differs by six bytes. The
release notes carry a 2.1.1 heading, while the release tag and embedded SOC
version both identify 2.1.3.
[QIDI 2.1.3 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v2.1.3)

## DNS and installer behavior

The 2.1.3 USB package adds `/etc/dhcpcd.exit-hook` with the `GLOBAL` policy.
On `BOUND`, `REBOOT`, and `RENEW` events it takes the DNS servers supplied by
DHCP, appends Cloudflare's `1.1.1.1` and Google's `8.8.8.8`, removes duplicates,
and writes up to four `nameserver` entries to `/etc/resolv.conf` in that order.
The hook rewrites the file and applies mode `0644`. The code that performs
the rewrite has no check for the printer's LAN-only setting. On networks that
supply internal DNS or manage the resolver through a symlink, this changes
which resolvers may receive queries and how the file is maintained.

The new block in the Debian `postinst` runs during `configure`. It unlinks
`/etc/resolv.conf` if it is a symlink, creates the file if needed, applies mode
`0755` to the hook, and restarts `dhcpcd` if the service is already active.
A failure to restart is ignored. This block precedes the existing check for
LAN-only or Internet mode. The rest of the maintainer script is byte-identical.
[Package entry hashes](../../analysis/firmware/2.1.3/comparison.json)

## Host application and MQTT

- The [xindi decompilation](FIRMWARE-2.1.3-XINDI.md) shows that the periodic
  device report now runs at hourly intervals when the printer is bound
  and twelve-hour intervals when unbound. The worker skips a missing IP
  and resets its clock when it observes a binding change. The report
  error callback now handles application code `40004` by stopping P2P
  and clearing local account, P2P and MQTT settings. Both startup thread
  launches for device update and binding disappear from `main`.
- The ARM64 host application `/root/xindi/build/xindi` adds a dependency on
  `libresolv.so.2` and imports `__res_ninit`, `__res_nquery`, and
  `__res_nclose`. Its `print_log()` routine now calls helpers for network
  checks, printer configuration, time, and a Moonraker user report. The new
  `check_network()` calls a timed hostname resolver through its helpers.
  Diagnostic labels cover DHCP and active DNS, routing and physical link
  state, the API's HTTPS endpoint, and MQTT connectivity and TLS. The
  [USB log export](FIRMWARE-2.1.3-XINDI.md#usb-log-export) now checks
  for a disk first. Review device identifiers, network details and
  Moonraker usernames in the resulting logs before sharing them.
- The [Moonraker MQTT decompilation](FIRMWARE-2.1.3-MQTT.md) shows a
  one-second timer that combines rapid state changes. It publishes the
  latest summary with QoS 1 and records it after the publish completes.
  A five-second timeout and five-second retry delay apply, with a
  300-second retry window. A new focused subscription can publish the
  returned Klipper snapshot immediately. Startup and reconnect share
  report-topic setup and drop the explicit offline last will. Clean
  shutdown still sends offline presence.
- Both releases can log [a missing job UID at startup](FIRMWARE-2.1.3-MQTT.md#missing-job-uid-at-startup)
  when Klipper omits `print_stats.uid`. The MQTT callback skips its initial
  summary check, but Moonraker keeps the status subscription active.
- `extensions.so`, `frp_manager.so`, and all other supplied Moonraker files
  match 2.1.1 by SHA-256.

## Box, motion controllers, and screen

- The [controller decompilation](FIRMWARE-2.1.3-CONTROLLER.md) found that
  `MultiColorController.get_status` now returns 13 top-level fields instead
  of six while `initialized` is false. The seven new defaults match the keys
  already present after initialization. Changes in compiler inlining explain
  the size differences in the load, unload and RFID wrappers. All 146 wrapper
  names match 2.1.1. The literal `is_tool_change` remains absent.
- The Box detection, extras, RFID, and stepper modules and
  `mcu_box_to_v1_1.1.1.bin` match 2.1.1 by SHA-256. The
  [2.1.1 live review](FIRMWARE-2.1.1-LIVE-REVIEW.md#the-output-clock-defect-remains-the-status-shim-needs-a-different-assessment)
  observed the output-clock issue in the identical `box_extras.so`.
  The [2.1.3 Box guard review](FIRMWARE-2.1.3-CONTROLLER.md#live-box-guard-review)
  confirmed that both outputs still needed correction. The motion sensor
  still used the PB0 interrupt path and automatic insertion remained enabled.
- The archive supplies no separate mainboard or toolhead MCU image. The
  host version file changes SOC `V2.1.1` to `V2.1.3` and UI `V211`
  to `V213`, with MCU still labelled `V0.12.0`. The Debian package
  version is `1.0.1` in both releases.
- Both screen images are 20,540,552 bytes. The visible ASCII label changes
  from `UI:211` to `UI:213`. One other byte nearby and the last four
  bytes differ. The role of those five bytes was not verified.

## Inputs and reproduction

The USB-to-USB comparison covered all Debian control and data entries. The
data archives have 1,161 identical regular files, four changed files and one
new file. There are no package paths unique to 2.1.1. The new `/etc` directory
entry accompanies the hook. The control archive's only change is `postinst`.
[Entry counts and deltas](../../analysis/firmware/2.1.3/comparison.json)

The [earlier 2.1.1 analysis](FIRMWARE-2.1.1.md) uses the 11 November Aliyun OTA
sample. Its UI and every unpacked file except `xindi` match the 2.1.1 USB
package. The version file labels both builds `V2.1.1`. The public source
tags for 2.1.1 and 2.1.3 differ only in `README.md` and point to the
same Klipper and Moonraker submodule commits. The USB analysis used the
release assets to establish which changes shipped.
[Public tag comparison](https://github.com/QIDITECH/QIDI_PLUS4/compare/Plus4_v2.1.1...Plus4_v2.1.3)

1. Download the RAR assets from the [2.1.1 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v2.1.1)
   and [2.1.3 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v2.1.3).
   Verify their SHA-256 hashes against the comparison evidence. Both hashes
   matched the digests in QIDI's GitHub release asset metadata.
2. Extract `QD_Plus4_SOC` and `QD_Plus4_UI` with a RAR5-capable extractor.
   The 2.1.3 RAR has the two files at its root, although the release note
   refers to a `QD_Update` folder. The documented USB discovery path
   expects both payloads under `QD_Update/` at the USB root.
   [USB update discovery](FIRMWARE-FLASHING.md#offline-usb-update-discovery)
3. Use `dpkg-deb --control` and `dpkg-deb --extract` to inspect each SOC
   package offline. Compare entry metadata and SHA-256 by archive path,
   excluding timestamps and archive order. Read the `postinst` diff and new
   hook as text. Use `cmp -l` for the screen byte differences. Its output
   is one-based, while the evidence records zero-based offsets.
4. Use `readelf -n -d` and `nm -a -S -C` on the three changed ELF files
   to inspect build IDs, libraries, function sizes and names. The MQTT
   descriptions are in `__pyx_doc_` data symbols. Use the
   [Cython wrapper decoder](../../tools/Generate-QidiEstimatedSource.py)
   to ignore method-table ordinals when comparing wrapper names.

The comparison ran offline against the downloaded packages and the retained
OTA sample. It did not install firmware, run vendor scripts, access a printer,
or check the current OTA rollout.
