# Tools

[Repository home](../README.md) · [Documentation](../docs/README.md)

Run tools from the repository root unless a command says otherwise.

## Back up a printer

[`Backup-QidiPlus4.ps1`](Backup-QidiPlus4.ps1) streams printer filesystem
backups over SSH and SCP. From PowerShell on Windows:

```powershell
.\tools\Backup-QidiPlus4.ps1 `
  -Printer 'box=192.168.1.50','no-box=192.168.1.51'
```

Replace the example addresses. The script downloads the inventory, verifies
each compressed archive, and records its SHA-256 digest. Use `-Expand` to
extract verified archives locally.

Output goes under `data/printer-backups/`, which is ignored by Git. Backups may
contain credentials, databases, and SSH material. These are filesystem/source
backups; MCU flash readbacks use the procedures in the
[flashing reference](../docs/firmware/FIRMWARE-FLASHING.md).

## Independent Plus4 firmware

[`plus4_firmware.py`](plus4_firmware.py) builds an ARM64 package from
pinned upstream Klipper, Moonraker and Katapult sources. It requires no
QIDI binaries. See [Plus4 Unofficial](../docs/firmware/UNOFFICIAL-PLUS4.md)
for build instructions, verification and the experimental bootloader layout.

## Firmware analysis

- [`Prepare-QidiAnalysisSnapshots.py`](Prepare-QidiAnalysisSnapshots.py)
  verifies and extracts the compact private 1.1.2, 1.7.3 and 1.8.2 snapshots.
  Start with the [local data guide](../data/README.md#verify-and-extract-snapshots).
- [`Analyze-QidiFirmware.py`](Analyze-QidiFirmware.py) compares extracted
  1.7.3 and 1.8.2 filesystems.
- [`Analyze-QidiFirmwareLineage.py`](Analyze-QidiFirmwareLineage.py) produces an ordered multi-release file,
  source-patch, native-component and `xindi` lineage.
- [`Export-QidiComponentReference.ps1`](Export-QidiComponentReference.ps1) extracts native component metadata and
  drives the digest-pinned Ghidra container.
- [`Generate-QidiEstimatedSource.py`](Generate-QidiEstimatedSource.py) creates API-oriented Python outlines from
  retained Cython symbols.
- [`Compare-QidiController.py`](Compare-QidiController.py) indexes the paired
  2.1.1 and 2.1.3 Ghidra controller exports and DWARF inline records. See
  [inputs and reproduction](../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md#reproduce-the-comparison)
  for the optional `pyelftools` dependency and command.
- [`Compare-QidiMqtt.py`](Compare-QidiMqtt.py) matches the 2.1.1 and 2.1.3
  Moonraker MQTT wrappers, implementations and asynchronous bodies.
  See [MQTT reproduction](../docs/firmware/FIRMWARE-2.1.3-MQTT.md#reproduction)
  for the required exports and command.
- [`Compare-QidiXindi.py`](Compare-QidiXindi.py) prepares ELF address lists for
  [`ExportXindi.java`](ghidra/ExportXindi.java) and compares the two Plus4
  USB executables, including direct calls and literal references. See
  [xindi reproduction](../docs/firmware/FIRMWARE-2.1.3-XINDI.md#reproduction).
- [`Generate-QidiLineageSource.py`](Generate-QidiLineageSource.py) combines the published QIDI Box source with
  recovered API evidence.
- [`Generate-QidiCythonBaseline.py`](Generate-QidiCythonBaseline.py) creates Cython C templates from the published
  Python baseline.
- [`ghidra/`](ghidra/) contains the Java scripts used by headless Ghidra.
  [`ExportCoroutineBodies.java`](ghidra/ExportCoroutineBodies.java) exports
  `__pyx_gb_` implementations omitted by the named-wrapper exporter. Use it
  for async MQTT/agent logic; the [2.1.1 evidence guide](../analysis/firmware/2.1.1/README.md)
  records the headless invocation and input hashes.

See the [analysis indexes](../analysis/README.md) for output locations and
component-specific regeneration instructions.

## Mainline migration

[`migration/`](migration/README.md) contains the Armbian image helper,
reproducible MCU builder, upstream host bootstrap, SSH orchestrator, and guarded
remote flashing helper. Start with the [migration guides](../docs/migration/README.md)
before using printer-facing commands.
