# QIDI Plus4 GitHub release lineage (1.3.2 – 1.7.1)

QIDI published Plus4 firmware to <https://github.com/QIDITECH/QIDI_PLUS4> as
tagged releases whose `klipper` and `moonraker` submodules are pinned per
version. This extends the repository's filesystem-based lineage (1.1.2, 1.7.3,
1.8.2) with QIDI's own source for the intermediate versions, taken directly
from those tags. The [USB package comparison](../../docs/firmware/FIRMWARE-1.6.0.md)
adds evidence of what QIDI bundled in the installers.

## Method

For each release tag the pinned submodule commits were read from the
`QIDITECH/QIDI_PLUS4` tree. Source was inspected from clones of
`QIDITECH/klipper` and `QIDITECH/moonraker`; the orphaned 1.7.0 Klipper commit
(unreachable after a later branch rebase) was read through the GitHub contents
API. Only readable source, file inventories, and hashes are recorded here; no
QIDI release archive (`.rar`/`.zip`) is redistributed.

## Version → submodule map

| Release tag | Klipper (`PLUS4`) | Moonraker (`PLUS4`) | Box modules in the tagged Klipper tree |
|---|---|---|---|
| `Plus4_V1.3.2` | `b90736975bae` | `f8fad844d74e` | none |
| `Plus4_V1.4.0` | `b90736975bae` | `f8fad844d74e` | none |
| `Plus4_V1.4.2` | `b90736975bae` | `f8fad844d74e` | none |
| `Plus4_V1.4.3` | `b90736975bae` | `f8fad844d74e` | none |
| `Plus4_V1.6.0` | `a363ac03e0b4` | `f8fad844d74e` | none |
| `Plus4_v1.7.0` | `1c4531a5c12c` | `6a6d22641320` | **`.py` source** |
| `Plus4_v1.7.1` | `4bb7c6337936` | `6a6d22641320` | **compiled `.so`** |

1.3.2 through 1.4.3 share one Klipper and one Moonraker commit — those four
releases differ only in `config/`, `UI/`, and `other/`, not in MCU/host source.
There are four distinct Klipper commits and two distinct Moonraker commits
across the whole range.

## Box source and USB payloads

The tagged Klipper tree publishes the Box modules as readable Python in
**1.7.0** and replaces them with compiled Cython extensions in **1.7.1**.
The official **1.7.0 USB archive** already supplies all five as compiled
extensions with Box configuration and an MCU image.
[1.7.0 USB package evidence](../../docs/firmware/FIRMWARE-1.6.0.md#recovery-and-the-170-box-update)

QIDI-specific and Box `klippy/extras` modules in the tagged Klipper trees

| Module | ≤1.6.0 | 1.7.0 | 1.7.1 |
|---|---|---|---|
| `qdprobe.py`, `chamber_fan.py` | `.py` | `.py` | `.py` |
| `aht20_f`, `box_detect`, `box_extras`, `box_rfid`, `box_stepper` | — | **`.py`** | **`.so`** |
| `buttons_irq.py`, `box_heater_fan.py` | — | — | `.py` (new) |

QIDI's authoritative 1.7.0 `.py` source for the five Box modules is preserved,
with provenance and licensing, under
[`qidi-klipper-1.7.0-box-source/`](qidi-klipper-1.7.0-box-source/).

## Config surface

The tagged repository's `config/` contains only `gcode_macro.cfg` and
`printer.cfg` from 1.3.2 through **1.7.0**. At **1.7.1** it adds `box.cfg`,
`box1.cfg`–`box4.cfg`, `drying.conf`, `officiall_filas_list.cfg`,
`user_multi_color.qdini` and `saved_variables.cfg.bak`. The 1.7.0 USB
archive already supplies the Box configs, templates and filament list.

Per-version file inventories with sizes are in
[`config-inventory.csv`](config-inventory.csv); the module inventory is in
[`klippy-extras-inventory.csv`](klippy-extras-inventory.csv).

## Licensing note

QIDI's `klipper` fork is GPLv3 (its `COPYING` is the GPLv3 text), so all Box
source above is GPLv3. The widely-cited "MIT" community snapshot of these
modules is byte-identical to QIDI's GPLv3 1.7.0 source and does not override
that license. See [`qidi-klipper-1.7.0-box-source/README.md`](qidi-klipper-1.7.0-box-source/README.md)
and the repository [NOTICE](../../NOTICE).

## USB release archives

The [1.6.0 comparison](../../docs/firmware/FIRMWARE-1.6.0.md) inventories
the official 1.4.3 and 1.6.0 archives and checks the Box files shipped in
1.7.0. The release binaries are distributed by QIDI.
