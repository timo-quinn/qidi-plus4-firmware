# QIDI Plus4 firmware release notes

[Firmware research](README.md) · [QIDI’s public releases](https://github.com/QIDITECH/QIDI_PLUS4/releases)

This log covers stock Plus4 system firmware. It draws on QIDI’s public releases
and source tags, firmware packages and installed snapshots, and first-hand
reports where release records are missing. Dates shown for GitHub releases are
their publication dates. An installed snapshot establishes what that build
contained. It can include changes shipped in an earlier update. History
checked on 9 December 2026.

## 2.1.3 — 3 December 2026

- QIDI lists improved IoT connectivity. The USB package adds a DHCP hook that
  can append public DNS resolvers and rewrite `/etc/resolv.conf` even in LAN-only
  mode. The installer can restart `dhcpcd`.
- [xindi](FIRMWARE-2.1.3-XINDI.md) shortens periodic device reporting from
  twelve hours to one hour for bound printers. It stops P2P and clears
  local account and connection settings when the service reports a
  missing binding with code `40004`. USB log export now includes network
  diagnostics and a Moonraker user report.
- [Moonraker MQTT](FIRMWARE-2.1.3-MQTT.md) combines rapid state changes,
  waits for acknowledgement and retries failed summaries. Focused status
  can now start with the subscription snapshot. The explicit offline
  last will is gone, though a clean shutdown still sends offline presence.
- The screen changes from `V211` to `V213` with six differing bytes.
- The [Box controller](FIRMWARE-2.1.3-CONTROLLER.md) supplies seven additional
  defaults before initialization, including `box_count=0`. Both releases
  return the same 13 top-level keys after initialization and bundle the same
  Box MCU image.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v2.1.3) ·
[USB package comparison](FIRMWARE-2.1.3.md)

## 2.1.1 — 18 November 2026

- QIDI added a recording management page with batch deletion and support for
  newer QIDI Box firmware. QIDI directs users to QIDI Studio for Box filament
  settings and calls for up-to-date versions of QIDI Studio and QIDI Maker.
- Compared with installed 1.8.2, the inspected OTA package rewrites the Box task
  and status model and adds manual filament operations. Moonraker expands
  agent and P2P integration and adds MQTT subscriptions for selected live
  status. The bundled Box MCU image matches 1.8.2.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v2.1.1) ·
[OTA comparison](FIRMWARE-2.1.1.md) · [Installed-printer review](FIRMWARE-2.1.1-LIVE-REVIEW.md)

## 1.8.2 — Installed snapshot

- Compared with installed 1.7.3, adds a host-side multi-colour coordinator
  and updates the Box control modules. Moonraker adds persistent printer and
  account settings, cloud print requests, richer print history and file
  handling, compiled MQTT, and an FRP remote-access manager.
- The screen app adds matching account, region, print history and Box
  functions. The inspected kernel and boot files match 1.7.3.

[Installed firmware comparison](FIRMWARE-CHANGES.md)

## 1.8.1 — Reported update, June 2026

- Owners reported receiving 1.8.1 through the printer’s online updater. One
  owner also reported a successful USB reinstall using a package supplied by
  QIDI support. These reports establish availability. The changes in this
  build remain undocumented in the sources reviewed here.

[First-hand online update report](https://forum.drucktipps3d.de/forum/thread/48881-qidi-plus-4-firmware/?postID=599978) ·
[First-hand USB reinstall report](https://forum.drucktipps3d.de/forum/thread/48881-qidi-plus-4-firmware/?postID=600676)

## 1.7.3 — Installed snapshot

- The captured build includes compiled Box detection, RFID, heater and stepper
  components, a bundled Box MCU image, and touchscreen pages for slots,
  filament operations and drying. Moonraker reads slicer colour and extruder
  metadata for multi-colour jobs.
- Relative to the 1.1.2 factory snapshot, the installed build adds CPU and IRQ
  tuning and disables the legacy QIDILink startup path. The capture establishes
  that these features were present by 1.7.3.

[Installed firmware lineage](FIRMWARE-LINEAGE.md#transition-from-112-to-173)

## 1.7.2 — Reported update, October 2025

- Owners reported installing 1.7.2 through the printer’s online updater, and
  one reported receiving a USB package from QIDI support. The available
  reports give no reliable change list relative to 1.7.1.

[First-hand online update report](https://forum.drucktipps3d.de/forum/thread/44804-qidi-studio/?postID=536046) ·
[First-hand support report](https://forum.drucktipps3d.de/forum/thread/43583-qidi-plus-4-firmware-1-7-0-installation-nur-mit-vorsicht/?postID=535839)

## 1.7.1 — 6 August 2025

- Improves print resume and the message shown when material wraps during
  printing.
- The published Klipper tree replaces the five readable Box modules with
  compiled extensions, and the public configuration adds Box profiles, drying
  settings and filament data. The official 1.7.0 USB package already contained
  compiled Box modules and Box configuration.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v1.7.1) ·
[Source lineage](../../analysis/github-releases/README.md) · [1.7.0 package evidence](FIRMWARE-1.6.0.md#recovery-and-the-170-box-update)

## 1.7.0 — 22 July 2025

- Introduces QIDI Box multi-colour printing support and fixes a bug that
  prevented prints from being paused.
- The tagged Klipper tree includes readable Python for Box detection, control,
  RFID, stepper control and humidity sensing. The official USB package
  supplies all five as compiled extensions, adds Box configuration and
  templates, and bundles Box MCU application firmware 1.0.5.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v1.7.0) ·
[Preserved Box source](../../analysis/github-releases/qidi-klipper-1.7.0-box-source/README.md) ·
[USB package evidence](FIRMWARE-1.6.0.md#recovery-and-the-170-box-update)

## 1.6.0 — 16 November 2024

- Adds a network test, AX300 and AX600 Wi-Fi adapter support, and improved LAN
  operation. Fixes an online-update crash on disconnection and preserves settings
  across reboot after a language change.
- Starts chamber heating after the bed reaches the specified temperature.
  The packaged print-start macro adds Z tilt before mesh generation and
  defers the chamber request until after hotend warmup. The 40% chamber
  power cap carries forward from the 1.4.3 package.
- The USB package adds AIC8800 wireless drivers, a diagnostics page, and
  Fluidd 1.30.4. QIDI lists chamber, bed and nozzle temperature limits and
  reminders in Fluidd. Box host modules and MCU firmware appear in the
  next reviewed package, 1.7.0.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.6.0) ·
[USB package comparison](FIRMWARE-1.6.0.md)

## 1.4.3 — 21 September 2024

- QIDI lists revised chamber-heating logic. The downloaded 1.4.3 USB package
  already sets the chamber power cap to 40%. Its configuration matches
  QIDI’s October post-tag source update, which lowered the cap from 70%.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.4.3) ·
[USB package comparison](FIRMWARE-1.6.0.md#chamber-heating-and-print-start)

## 1.4.2 — Source tag

- QIDI’s 1.4.2 notes, preserved in the next source tag, list branding and
  translation updates and a chamber-heating fix at a particular print height.
- The public touchscreen files changed. The tagged configuration sets G-code
  arc resolution to 0.5 mm, down from 1.0 mm, and changes the configured
  extruder `max_temp` from 360 to 380. The Klipper and Moonraker source pins
  match 1.4.0.

[QIDI’s 1.4.2 notes](https://github.com/QIDITECH/QIDI_PLUS4/blob/9e244730a67065647a78047d7f8d5372defc331a/README.md#v142-update-content) ·
[QIDI source comparison](https://github.com/QIDITECH/QIDI_PLUS4/compare/fbe1eeeb4c0cc7087db19396d9dc015f7a8b0f68...946cbe8792619b358a5a15791e83de9842669348) ·
[Source lineage](../../analysis/github-releases/README.md)

## 1.4.0 — Source tag

- QIDI identifies this as the first Plus4 version supporting online updates.
  The 1.4.0 notes preserved in the next source tag describe a revised network
  settings page and a 370 °C extruder temperature limit.
- The public source tag points to the same commit as 1.3.2, so the tag gives
  little detail about the changes in the actual update package.

[QIDI update guide](https://wiki.qidi3d.com/en/X-Plus4/Manual/firmware-update) ·
[QIDI’s 1.4.0 notes](https://github.com/QIDITECH/QIDI_PLUS4/blob/946cbe8792619b358a5a15791e83de9842669348/README.md#v140-update-content) ·
[QIDI source tag](https://github.com/QIDITECH/QIDI_PLUS4/tree/Plus4_V1.4.0)

## 1.3.2 — 2 September 2024

- Adjusts the on-screen display and printer configuration. Adds a prompt
  when changing servers and server verification during device binding.

[QIDI release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.3.2)

## 1.1.2 — Factory image

- The factory image already contains QIDI-specific bed mesh and probing,
  saved Z offsets, interruptible heater waits and G-code, chamber fan control,
  modified Moonraker services and the `xindi` touchscreen application.
- The installed Klipper and Moonraker trees are primarily readable Python.
  The old QIDILink remote-access client was already present.

[Factory firmware lineage](FIRMWARE-LINEAGE.md#factory-112-was-already-a-substantial-fork)

## 1.0.0 — Factory version reported by a reviewer

- A launch-period review records 1.0.0 as the factory firmware on its Plus4.
  The review covers the printer in use and does not establish a version-specific
  change list.

[First-hand launch review](https://www.lesimprimantes3d.fr/test-qidi-plus-4-20241001/)
