# Connecting a slicer on a commissioned bench

The [handover companion](README.md#commissioned-single-spool-printing)
includes `slicer.py` and `studio.py`. Neither runs automatically. They
require no QIDI software. The bridge runs as a separate process and never
starts Klippy, changes the printer profile or controls stock services.

## Scope

The client contracts come from the public
[QIDIStudio host](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/Utils/OctoPrint.cpp)
and [QIDISlicer Moonraker host](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/src/slic3r/Utils/Moonraker.cpp).
Tests use independent request fixtures. Actual desktop builds, discovery,
device web views, cloud connections and real printing remain unverified.

| Request | Behaviour |
| --- | --- |
| `GET /api/version`, `GET /server/info` | OctoPrint compatibility probe and Moonraker version probe. The bridge identifies itself as `plus4-independent`. |
| `GET /printer/objects/list`, `GET /printer/objects/query` | One Klippy sample per request. Select fields with `?print_stats=state&display_status=progress`. If display status is absent the progress comes from virtual SD. |
| `POST /server/files/upload` | Multipart `root=gcodes`, optional `path`, `print=true` or `false`, optional `plateindex` for 3MF, then the `file` part last. Accepts a fixed content length and up to 256 MiB per file, subject to runtime free space. |
| `GET /server/files/list?root=gcodes` | Files in this bridge's temporary inbox. Names are logical labels. A 3MF entry represents only its selected G-code. |
| `POST /printer/print/start` | Supply `filename` as a query or JSON field. Starts a previously uploaded job using the current profile. |
| `POST /printer/print/pause`, `resume`, `cancel` | The corresponding local controls. The script endpoint accepts only `PAUSE`, `RESUME` and `CANCEL_PRINT`. Manual change confirmation stays local. |

### Connection

Use only on a supervised, isolated, independently commissioned bench.
Run as the resident service account in an interactive session. Start
read-only and check that the service is active.

```sh
python3 -I -B /usr/local/lib/plus4-handover/slicer.py
```

Forward the loopback listener from a trusted workstation with an
authenticated SSH connection to the bench. For example, with an existing
SSH host alias named `plus4-bench` use the following on the workstation.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:10088:127.0.0.1:17125 plus4-bench
```

Select the HTTP print host at `127.0.0.1:10088`. Use the contents of the
private temporary key file named at startup as the slicer's API key.
Every request requires `X-Api-Key`. A client that omits that header cannot
use this bridge. Never forward the Klippy socket or expose this HTTP
listener on a public interface. Stop with Ctrl+C. The inbox and key expire
on normal exit. Restart after a service change and configure the new key.

### Trusted uploads and printing

Restart with `--control` only when prepared for the slicer to start a
physical print. Only give the key to an operator trusted to run arbitrary
G-code. Job preflight checks specific hazards and cannot sandbox an
uploaded program. Use an independent stop and keep a local operator
present. Prepare homing, tramming, mesh, filament and guard state exactly
as for the corresponding [local start](README.md#local-operator-controls).

The bridge selects `start`, `start-colour` or `start-auto` from the
commissioned service. Normal uploads must already use the independent
job lifecycle. For `.3mf` and `.gcode.3mf` only the exact
`Metadata/plate_N.gcode` member is read. Plate numbering begins at 1
and defaults to 1. Duplicate or missing selections fail. Archive paths
never become host paths. A multipart name never goes into a command.

Up to 256 jobs can live in the inbox. Uploading the same name replaces
the inbox copy. Started jobs run from a separate frozen copy. Storage
must accommodate both plus any intermediate extraction or conversion.
A failed start can leave an uploaded file available. Check the status
after an error or disconnect before attempting another start. In automatic
mode a successful response acknowledges the initial feed request. Later
stalls, filament faults and print failures still require monitoring.

## Import a Plus4 preset

The opt-in `--studio-profile` flag requires the recognised
[0.4 mm Plus4 sequence](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/resources/profiles/X%204%20Series/machine/Qidi%20X-Plus%204%200.4%20nozzle.json)
on every upload. Preview a plain job offline first. Use a new output path.

```sh
python3 -m unofficial.handover.studio start-auto sliced.gcode review.gcode
```

Use `start` for a single spool with initial tool 0. In `start-auto` the
preset can begin on any mapped tool from `T0` to `T3`. The `EXTRUDER`
index in `PRINT_START` must match the initial tool selection. A bare
`M0` becomes a native `PAUSE` that requires a regular resume. Timed
variants are rejected. The importer requires relative extrusion and
the complete recognised shutdown block. It
preserves model commands and final clearance moves, omits vendor sensor
overrides and vendor unload commands, and ends with `PRINT_END`. The
commissioned controller can perform [automatic final unloading](README.md#automatic-unloading-at-print-end)
at that point. Include the preset's final park coordinates and final Z
in the measured travel plan. Without that option, remove the strand
manually under the local procedure after printing.

Use `start-auto` only for automatic changes with an independently measured
[parking area and station](README.md#automatic-parking-for-slicer-changes).
The converter checks source and destination, cutter, unload, flush and
return sequence. Each verified exchange becomes one native tool selection.
The independent service controls travel and purge distances. All materials
must share the commissioned print temperature. Mixed temperatures,
unrecognised profile variants, timelapse, relative XYZ movement and
supervised changes are outside this importer. Conversion alone does not
establish printability. Review the complete output including all geometry,
temperatures, travel clearances and any custom G-code before use.
