# QIDI Plus4 firmware 1.6.0 compared with 1.4.3

[Firmware release notes](FIRMWARE-RELEASE-NOTES.md) · [Package evidence](../../analysis/firmware/1.6.0/comparison.json) · [File inventory](../../analysis/firmware/1.6.0/package-files.csv)

The official 1.6.0 USB update couples chamber heating to bed temperature,
changes the print-start sequence, and supplies a new screen application,
Fluidd 1.30.4 and AIC8800 wireless drivers. The package also supplies a
QIDILink client binary. The next official USB package, 1.7.0, already bundles
compiled Box extensions alongside the readable Box source QIDI published in
the tagged Klipper tree.
[QIDI 1.6.0 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.6.0) ·
[QIDI 1.7.0 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v1.7.0)

## Chamber heating and print start

- The stock 40% chamber PWM cap is already present in the downloaded 1.4.3
  package. Both 1.4.3 configuration files match QIDI’s October 23 post-tag
  source commit by SHA-256. That commit records the cap changing from 70%
  to 40%. [QIDI’s October 1.4.3 config update](https://github.com/QIDITECH/QIDI_PLUS4/commit/d944264bea72b721ad834b6b7c3a7c6317903d8f)
- In 1.6.0, the stock chamber configuration accepts nonzero targets from
  45 °C to 65 °C through the chamber temperature command. With bed coupling
  enabled, a chamber request raises the bed target to at least the requested
  chamber temperature plus 25 °C. The chamber PID holds its output off until
  the bed target is at least 70 °C and the measured bed temperature is at
  least the target minus 2 °C. The chamber’s initial heater verification
  accounts for the wait while the bed warms.
- The stock `PRINT_START` macro keeps the chamber off through bed warmup,
  Z tilt and mesh generation. It requests chamber heat after the hotend
  reaches its target and continues without the previous blocking chamber
  wait. The `G29` path also waits briefly if the chamber was heating and can
  generate a default mesh when the saved profile is missing. The cancellation
  macro adds a move away from the nozzle-wiping area when needed.

The official 1.6.0 `printer.cfg` matches the uppercase release tag byte for
byte. The packaged `gcode_macro.cfg` adds a comment and the active
`Z_TILT_ADJUST` step before `G29` to the tagged version. The public Klipper pin
does not contain the new bed-coupling implementation found in the package’s
`heaters.py`, `heater_bed.py` and `verify_heater.py`.
[1.6.0 tagged configuration](https://github.com/QIDITECH/QIDI_PLUS4/tree/f2b5caf92080c19acf7ab86630db99bdea8ee845/config) ·
[Klipper tag pin](https://github.com/QIDITECH/klipper/commit/a363ac03e0b4d0bf5dfdc2b6a79f5d270e906e08) ·
[Package hashes](../../analysis/firmware/1.6.0/package-files.csv)

## Networking, web UI and screen

- The overlay supplies four AIC8800-family kernel modules under
  `5.16.20-rockchip64` and 24 firmware files under the AIC8800DC and D80
  directories. Its install script adds `depmod`. QIDI lists AX300 and AX600
  adapter support. The package evidence identifies the driver families, and
  adapter compatibility was not tested on hardware.
- The installer’s existing LAN/Internet mode branch is retained. Its Internet
  branch enables and starts QIDILink. The overlay now supplies
  `/root/QIDILink-client/udp_server`. The factory 1.1.2 image already contained
  a legacy QIDILink client. [Installed firmware lineage](FIRMWARE-LINEAGE.md#host-service-changes)
- The new AArch64 `xindi` executable adds a network diagnostics page and
  routines named `begin_network_detect`, `initial_network_detect_page` and
  `get_delay`. The new `begin_network_detect` routine calls the page
  initializer. The touchscreen resource embeds `UI:160`, up from
  `UI:143`, and grows by 212,800 bytes.
- The overlay supplies 170 Fluidd files. Its version markers report
  `v1.30.4`. QIDI lists temperature limits and reminders in Fluidd and fixes
  for interrupted online updates and settings lost after changing language.
  Those UI behaviors were outside the static comparison.

[QIDI release notes](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.6.0) ·
[Package evidence](../../analysis/firmware/1.6.0/comparison.json)

## Recovery and the 1.7.0 Box update

- The 1.6.0 overlay supplies the same `plr.sh` as 1.4.3. Its printer
  configuration references `plr.cfg` and other base-image includes omitted
  from the update. The overlay omits `save_variables.py` too. The hlab legacy
  profile fingerprints the published Klipper source for that file and checks
  the installed version before enabling its optional write optimization.
  These packages do not establish the complete power-loss recovery setup on
  an installed 1.6.0 printer.
  [hlab's 1.6.0 review](https://github.com/cl-tim/hlab/blob/d2f34225ef0925d39836f7d7ab79ef384f67a463/internal/printerlab/migration/SOURCES.md#legacy-plus4-160-profile)
- The 1.6.0 package contains no Box host modules or Box MCU image. The official
  1.7.0 USB package contains five AArch64 Cython extensions, Box templates and
  configuration, and a bundled Box image named `mcu_box_to_v1_1.0.5.bin`.
  Each of the 116 functions and methods in QIDI’s published Python source has
  a corresponding wrapper in the 1.7.0 binaries. The three additional
  `BoxExtras` commands previously observed in the 1.7.3 and 1.8.2 binaries
  are absent from the 1.7.0 archive. Named wrappers establish source lineage
  and API coverage. Behavior can differ within a function of the same name.
  [Published Box source](../../analysis/github-releases/qidi-klipper-1.7.0-box-source/README.md) ·
  [Later binary lineage](../../analysis/components/LINEAGE-ANALYSIS.md)

## Inputs and reproduction

All three RAR files contain `QD_Update/QD_Plus4_SOC` and
`QD_Update/QD_Plus4_UI`. Their SOC packages identify as `QIDI-X-Plus4`
version `1.0.1` for Debian `arm64`. The SOC and UI versions are recorded in
`/root/xindi/version`. Both 1.4.3 and 1.6.0 report MCU `V0.12.0`. Neither
archive contains a standalone mainboard or toolhead image.

The 1.6.0 SOC update has 212 regular data files. The path comparison against
1.4.3 finds 200 added paths, six changed paths and six that match. All 1.4.3
paths are present. On the control side only `postinst` changes. Added package
paths can replace files the base system already had.
[Regular file comparison](../../analysis/firmware/1.6.0/package-files.csv)

1. Download the RAR assets from the [1.4.3 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.4.3),
   [uppercase 1.6.0 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_V1.6.0)
   and [1.7.0 release](https://github.com/QIDITECH/QIDI_PLUS4/releases/tag/Plus4_v1.7.0).
   The older lowercase `Plus4_v1.6.0` tag identifies a different source
   revision. QIDI published the official 1.6.0 release on 16 November 2024
   and attached the current RAR on 4 December 2024. GitHub’s asset metadata
   has no digest for the 1.4.3 or 1.6.0 RAR.
   The computed 1.6.0 SHA-256 matches the earlier hlab review, and the computed
   1.7.0 SHA-256 matches the GitHub asset digest.
   [Release metadata and hashes](../../analysis/firmware/1.6.0/comparison.json)
2. Extract both files with a RAR5-capable extractor. Use `dpkg-deb --control`
   and `dpkg-deb --extract` to inspect the SOC package offline. Compare
   Debian archive entries by path, type, mode, owner and SHA-256. Exclude
   archive order and timestamps. Compare the text files directly to check the
   chamber, macro and installer changes.
3. Use `readelf -n -d` and `nm -a -S -C` to inspect the `xindi` builds.
   For the 1.7.0 Box extensions, check the `PyInit_` exports and decode
   `__pyx_pw_` names using
   [the Cython wrapper decoder](../../tools/Generate-QidiEstimatedSource.py).
   Match them to functions and class methods in the published Python source.

The analysis was static. No vendor program or installer ran, and no printer
was updated or used to verify runtime behavior.
