# Firmware analysis artifacts

Start with the [three-way lineage report](../../docs/firmware/FIRMWARE-LINEAGE.md), then
the detailed [firmware change report](../../docs/firmware/FIRMWARE-CHANGES.md). They
cover factory 1.1.2 through 1.8.2 across Klipper, Moonraker,
`xindi`, QIDILink, the release payload, services and captured firmware images.
See [firmware flashing research](../../docs/firmware/FIRMWARE-FLASHING.md) for the recovered offline,
online, toolhead, QIDI Box and touchscreen update paths.

The [2.1.1 comparison](../../docs/firmware/FIRMWARE-2.1.1.md) extends the research
with the newer OTA overlay against installed 1.8.2. Its
[reviewed evidence](2.1.1/README.md) includes input hashes, matching-file and
native component inventories, API deltas and the readable Moonraker patch.

The [1.6.0 comparison](../../docs/firmware/FIRMWARE-1.6.0.md) checks the 1.4.3
and 1.6.0 USB payloads and verifies the compiled Box modules in 1.7.0.
The [package evidence](1.6.0/comparison.json) and [file inventory](1.6.0/package-files.csv)
record what was shipped.

The [2.1.3 comparison](../../docs/firmware/FIRMWARE-2.1.3.md) compares official
USB releases and cross-checks the 2.1.1 OTA input. Its
[package evidence](2.1.3/comparison.json) records provenance, file hashes, path
and screen-byte deltas, and selected ELF findings.
The [Box controller follow-up](../../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md)
links the [status defaults and ARM64 call sites](2.1.3/controller-diff.json)
to a [paired inventory of all 146 Cython wrappers](2.1.3/controller-wrappers.csv).
The [Moonraker MQTT comparison](../../docs/firmware/FIRMWARE-2.1.3-MQTT.md)
records [timer constants and call sites](2.1.3/mqtt-diff.json) and pairs
[wrappers with their asynchronous bodies](2.1.3/mqtt-routines.csv).
The [xindi comparison](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md)
records [decompiler coverage, call sites and P2P settings](2.1.3/xindi-diff.json)
and indexes [54 reviewed routines](2.1.3/xindi-routines.csv).

Supporting evidence:

* `file-changes.csv` and `file-change-summary.json` contain the selected
  filesystem comparison;
* [`lineage/`](lineage/) contains the ordered 1.1.2-to-1.7.3-to-1.8.2 file,
  native-component, source-patch and `xindi` evidence;
* `patches/` contains readable diffs against each embedded repository's
  recorded upstream commit, plus additive patches for untracked source;
  `*.skipped.txt` records source paths excluded because they were binary,
  NUL-bearing, or not UTF-8;
* `xindi-metadata.json`, `xindi-symbols-*.txt` and
  `xindi-filtered-strings-*.txt` contain the touchscreen binary comparison;
* `toolhead-mcu-dictionary.json` is the Klipper command dictionary extracted
  from the toolhead flash dump (stock Klipper; see
  [`../../docs/firmware/TOOLHEAD-MCU-FIRMWARE.md`](../../docs/firmware/TOOLHEAD-MCU-FIRMWARE.md));
* `../components/` contains ELF metadata, symbols, strings, ARM64
  disassembly and Ghidra pseudocode for QIDI's compiled Python extensions;
* `../components/estimated-source/` contains generated, non-runnable
  Python-shaped API outlines for those extensions.

Regenerate the filesystem and `xindi` artifacts with
`tools/Analyze-QidiFirmware.py`. Regenerate the estimated source outlines
with `tools/Generate-QidiEstimatedSource.py`. The original Cython source
cannot be recovered exactly from native `.so` files; the outlines are an
index into retained binary evidence, not replacement firmware.
