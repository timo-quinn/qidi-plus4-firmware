# Plus4 2.1.1: closing the installed-file comparison gaps

[Earlier analysis](FIRMWARE-2.1.1.md) · [Sanitized comparison evidence](../../analysis/firmware/2.1.1/installed-files-summary.json)

The **20 November 2026** upgrade supplied a fuller immediate pre-upgrade
baseline. It closes almost all of the file-coverage uncertainty in the earlier
report, without uncovering another large host software update. The main newly
confirmed point is that most files merely supplied by 2.1.1 were already
present with exactly the same bytes on this 1.8.2 installation.

## Inputs and limits

The input is the verified hlab recovery archive, SHA-256
`36cf8569ce171f68ed494e288427c5ecaed8aff9d74dfd70833a09037fc34490`.
Its `files-before.tar.gz` records files present immediately before installation;
the comparison target is the same reviewed 2.1.1 overlay used by the
[earlier analysis](FIRMWARE-2.1.1.md#inputs-and-scope). The new baseline remains
a customized installed printer, rather than a clean vendor 1.8.2 release image.
Hashes and aggregate results are in the
[comparison evidence](../../analysis/firmware/2.1.1/installed-files-summary.json).

| Comparison | Identical | Different | Absent before upgrade |
| --- | ---: | ---: | ---: |
| All 1,165 regular payload paths | 1,147 | 17 | 1 |
| The 1,045 paths missing from the earlier snapshot | 1,042 | 2 | 1 |

The single absent path is `home/mks/printer_data/config/filament-0.4.json`.
This proves its absence on this printer before installation; it does not date
its first appearance in every QIDI release. All ten previously identified
changed non-configuration components, including the embedded version file,
have immediate pre-upgrade bytes matching the retained 1.8.2 baseline. The
previous Box-controller, Moonraker and `xindi` conclusions therefore retain
their original comparison basis.
[Evidence](../../analysis/firmware/2.1.1/installed-files-summary.json)

## Components now confirmed already present

| Supplied component | Files | Immediate pre-upgrade comparison |
| --- | ---: | --- |
| Fluidd, including its nested frontend tree | 447 | All identical |
| Moonraker Python environment files | 522 | All identical |
| Klippy Python environment files | 39 | All identical |
| Wireless firmware blobs/configuration | 24 | All identical |
| Wireless kernel modules | 4 | All identical |

Fluidd's supplied `release_info.json` reports **v1.30.4**, and both that file
and every other supplied frontend file match the immediate pre-upgrade copy.
Thus 2.1.1 did not upgrade those frontend bytes on this machine. The same
applies to the supplied Python environment and AIC wireless files; their
presence in the payload alone is not evidence of a newly installed dependency
or driver revision. This comparison covers supplied paths, rather than every
file in each installed environment.
[Counts and release-info hashes](../../analysis/firmware/2.1.1/installed-files-summary.json)

## Two extra differences come from local customization

The previously uncaptured `scripts/plr/plr.sh` differs because its old
434-byte contents exactly match this repository's rendered
[`plr-hardening/plr.sh.in`](../../plr-hardening/plr.sh.in). The vendor payload
contains a 2,777-byte legacy recovery builder instead. It reads temperatures
and the line number from saved variables, selects the first cached G-code
file, and replays historical `M106` lines. These are the legacy behaviours
addressed by the [existing PLR hardening](../../plr-hardening/README.md), rather
than evidence that QIDI added that hardening to 2.1.1. A normal vendor
installation can replace the local hardened wrapper unless the upgrade
preserves it.
[Comparison evidence](../../analysis/firmware/2.1.1/installed-files-summary.json)

The other extra difference, `home/mks/cfg_with_1`, contains local unload-slot
validation, error handling and G-code-state save/restore additions in the
pre-upgrade copy. Both copies retain `use_irq: True` and `debounce_us: 50`.
This is a customized-template comparison, not a clean vendor macro delta.
The supplied template also does not incorporate the polling mitigation
described in the [Box watchdog findings](../fixes/QIDI-BOX-WATCHDOG-RESET.md).
[Comparison evidence](../../analysis/firmware/2.1.1/installed-files-summary.json)

The upgrade used hlab's preserve policy, which restores configuration, Box
templates and the installed PLR script before starting Klipper. Therefore
package-versus-backup differences in those paths do not mean their vendor
defaults became the active post-upgrade configuration.
[Preserve-policy implementation](https://github.com/cl-tim/hlab/blob/5c3e0b229d9bc204e4442a60c792f87df955df1a/internal/printerlab/migration/tools/migration/update-qidi.py)

## Reproduction

Verify the recovery archive hash above, open `files-before.tar.gz` with
Python's `tarfile` module, and hash regular members matching the 1,165
`data.tar.xz` regular-file records in the reviewed package inventory. Compare
those SHA-256 values with the payload records, then cross-reference the old
[`matched-files.csv`](../../analysis/firmware/2.1.1/matched-files.csv) and the
earlier local comparison inventory. No maintainer script or vendor executable
needs to run. Private configuration bytes and device identifiers are excluded
from the published evidence.

This follow-up concerns file provenance. It does not establish physical
load/unload, RFID, runout, drying or print-recovery behaviour; those require
separate controlled runtime checks.
