# Firmware research

[All documentation](../README.md) · [Repository home](../../README.md)

Start with the lineage report for an overview, then use the detailed comparison
or controller-specific reference.

| Guide | Scope |
| --- | --- |
| [Firmware release notes](FIRMWARE-RELEASE-NOTES.md) | Version-by-version stock Plus4 changes from QIDI’s releases, source tags and reviewed firmware |
| [Firmware lineage](FIRMWARE-LINEAGE.md) | Factory 1.1.2 → installed 1.7.3 → installed 1.8.2 |
| [Plus4 Unofficial](../../unofficial/README.md) | Independent ARM64 host and controller package built from upstream source, verification and GitHub prereleases |
| [Firmware 1.6.0](FIRMWARE-1.6.0.md) | 1.6.0 vs. 1.4.3 USB packages, including chamber control, print start, Wi-Fi, Fluidd, and the 1.7.0 Box payload |
| [Firmware changes](FIRMWARE-CHANGES.md) | Detailed 1.7.3 vs. 1.8.2 comparison: Klipper, Moonraker, QIDI services, touchscreen, update payloads |
| [Firmware 2.1.3](FIRMWARE-2.1.3.md) | 2.1.3 vs. 2.1.1 USB packages, including DNS policy, host diagnostics, MQTT, Box, and screen changes |
| [2.1.3 Box controller](FIRMWARE-2.1.3-CONTROLLER.md) | Status defaults, compiler changes across 146 wrappers and the [live Box guard review](FIRMWARE-2.1.3-CONTROLLER.md#live-box-guard-review) |
| [2.1.3 Moonraker MQTT](FIRMWARE-2.1.3-MQTT.md) | Summary acknowledgements, retries, report topics, focused updates and the [missing job UID at startup](FIRMWARE-2.1.3-MQTT.md#missing-job-uid-at-startup) |
| [2.1.3 xindi](FIRMWARE-2.1.3-XINDI.md) | Periodic device reports, account binding, P2P startup, USB logs and network diagnostics |
| [Firmware 2.1.1](FIRMWARE-2.1.1.md) | 2.1.1 OTA overlay vs. installed 1.8.2: Box controller rewrite, Moonraker/MQTT integration, P2P and compatibility limits |
| [2.1.1 installed-file comparison](FIRMWARE-2.1.1-INSTALLED-FILES.md) | Fuller pre-upgrade baseline resolves Fluidd, environment, wireless and local-preservation gaps |
| [2.1.1 live follow-up](FIRMWARE-2.1.1-LIVE-REVIEW.md) | Installed hashes, live Box schemas, registered commands, existing mitigations and LAN notifications |
| [Downloading and flashing](FIRMWARE-FLASHING.md) | Update sources, package flow, controller flashing and recovery paths |
| [Toolhead MCU](TOOLHEAD-MCU-FIRMWARE.md) | Load-cell handling, timing, and recovered command dictionary |
| [Hardware inventory](LIVE-HARDWARE-INVENTORY.md) | Captured hardware, boot, MCU, USB, and service comparison |

## Files and supporting evidence

- [Firmware files and private backups](../../data/README.md), including v1.8.2 snapshots and MCU readbacks.
- [Generated firmware evidence](../../analysis/firmware/README.md).
- [Published source releases, 1.3.2–1.7.1](../../analysis/github-releases/README.md).
- [Compiled component reference](../../analysis/components/INDEX.md).
- [Analysis tools](../../tools/README.md#firmware-analysis).

For an operational conversion workflow, use the [migration guides](../migration/README.md).
