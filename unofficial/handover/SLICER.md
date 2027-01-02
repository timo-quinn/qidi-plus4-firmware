# Connecting a slicer on a commissioned bench

For the consolidated alpha.18 release, start with [the hlab installation guide](../INSTALL.md).

The [handover companion](README.md#commissioned-single-spool-printing)
includes `slicer.py`, `octoprint.py`, `job_library.py` and `studio.py`. The bridge uses
the host Python standard library including `sqlite3`. It requires no
QIDI software. The bridge runs as a separate process and never
starts Klippy, changes the printer profile or controls stock services.

## Scope

The client contracts come from the public
[QIDIStudio host](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/Utils/OctoPrint.cpp)
and [QIDISlicer Moonraker host](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/src/slic3r/Utils/Moonraker.cpp).
Tests use independent request fixtures. Actual desktop builds, LAN operation,
device web views, cloud connections and real printing remain unverified.

| Request | Behaviour |
| --- | --- |
| `GET /api/version`, `GET /server/info` | OctoPrint compatibility probe and Moonraker version probe. The bridge identifies itself as `plus4-independent`. |
| `GET /printer/objects/list`, `GET /printer/objects/query` | One Klippy sample per request. Select fields with `?print_stats=state&display_status=progress`. If display status is absent the progress comes from virtual SD. |
| `POST /server/files/upload` | Multipart `root=gcodes`, optional `path`, `print=true` or `false`, optional `plateindex` for 3MF, and one `file` part. Fields may come before or after the file. Accepts a fixed content length and up to 256 MiB per file, subject to runtime free space. |
| `GET /server/files/roots`, `GET /server/files/list?root=gcodes`, `GET /server/files/directory?path=gcodes` | Inspect the virtual root, list the whole library or browse one logical folder. Add `extended=true` to directory queries for metadata. Both `gcodes/` and the display client's `gcodes//.cache` lookup are accepted. |
| `POST /server/files/directory`, `DELETE /server/files/directory` | Create a logical folder or remove an empty one. Supply `path` including the `gcodes/` prefix. |
| `POST /server/files/move`, `POST /server/files/copy` | Move, rename or copy a job or folder. Supply `source` and `dest` including the `gcodes/` prefix. |
| `GET /server/files/metadata?filename=part.gcode`, `GET /server/files/thumbnails?filename=part.gcode` | Stored job properties, recognised slicer comments and embedded PNG and JPEG previews. |
| `POST /server/files/zip` | [Collect saved files](#export-a-collection) in a temporary archive. Also available as `server.files.zip`. |
| `POST /server/files/metascan` | Rebuild [metadata for a saved job](#rescan-saved-jobs) using `filename` in control mode. Also available as `server.files.metascan`. |
| `GET /server/files/gcodes/{path}` | Download the prepared G-code or a preview, optionally with a numeric `date` query. Add `plateindex` for a specific prepared 3MF plate. |
| `DELETE /server/files/delete_batch_file` | Send `path` as one `gcodes/` path or a JSON array of up to 256 distinct job paths. Also available as `server.files.delete_batch_file`. |
| `DELETE /server/files/gcodes/{path}` | Remove a saved job and its previews in control mode. A running job has its own copy. |
| `POST /printer/print/start` | Supply `filename` as a query or JSON field. Starts a previously uploaded job using the current profile. Use `plateindex` to select a [saved plate](#saved-3mf-plates). |
| `POST /printer/multi_color_controller/set_filament_info` | Assign a [display label](#import-and-label-a-spool) using a local preset. Requires control mode. |
| `POST /printer/multi_color_controller/flow_stop` | Request interruption of an active Box feed or colour operation. No parameters. |
| `POST /printer/print/pause`, `resume`, `cancel` | The corresponding local controls. The script equivalents are `PAUSE`, `RESUME` and `CANCEL_PRINT`. Manual change confirmation stays local. |

### OctoPrint compatibility

The stock 2.1.3 Moonraker configuration enables `octoprint_compat`.
The independent bridge implements the following HTTP requests with the
same loopback and authentication requirements as its Moonraker API.
These responses use top-level fields without a JSON-RPC `result` wrapper.

| Request | Response or action |
| --- | --- |
| `GET /api/version`, `GET /api/server` | Stock compatibility version `1.5.0`, with `plus4-independent` in the version text. This describes the protocol. The host does not install OctoPrint. |
| `GET /api/currentuser`, `POST /api/login` | Acknowledge an already authenticated request. Login accepts an empty request or JSON `{"passive":true}`. No session, admin rights or credentials are issued. |
| `GET /api/settings`, `GET /api/printerprofiles` | Camera availability and the current Plus4 heater profile. No UFP plugin is advertised. |
| `GET /api/printer`, `GET /api/job` | State flags, bed and nozzle readings, and available progress for an active job. The bridge omits private filenames and paths. |
| `POST /api/files/local` | The same multipart upload and preflight as `/server/files/upload`, with optional `select=true` or `false`. Only `print=true` requests an immediate start. |
| `POST /api/files/moonraker/gcodes/{path}` | Send `{"command":"select","print":true}` to start that saved job. Add `plateindex` for a saved plate. Without `print` the bridge checks the selection without starting or changing the default. Optional `uid` must be `native` and `need_extract` must be a JSON boolean. |
| `POST /api/printer/command` | Submit one script in `commands`, for example `{"commands":["PAUSE"]}`. The existing G-code allowlist and manual control settings apply. |

Uploads, selections and commands require `--control`. Uploads return HTTP
201 with a relative `Location` for selection. The body includes the
Moonraker file change, `print_started` and `print_queued`, plus local
resource and download references. A packaged Klippy replay tests a
stored Studio job across bridge restarts, checks its paused state and
cancels it through this interface. No external client application was
involved in that replay.

Moonraker clients can also use `GET /printer/list_endpoints` or
`printer.list_endpoints` to discover the exposed Klippy interfaces.
Subscriptions require WebSocket. Private handover commands remain local.

### Interrupting a job

The 2.1.3 web client can send extra POST requests after print cancellation.
The following calls take no parameters and require control mode. They also
work as `printer.breakmacro`, `printer.breakheater` and `printer.emergency_stop`.

* `/printer/breakheater` interrupts an active virtual SD `M190`, `M109` or
  `TEMPERATURE_WAIT`. It clears heater targets and raises a command error
  at the next wait report or command return. This aborts the enclosing
  macro before it can set another target. The SD error handler runs
  `CANCEL_PRINT` and the job may report an error. Ordinary cancellation
  also checks for an active wait.
* `/printer/breakmacro` interrupts the same waits and signals an active
  preparation, loader or colour operation to stop at its next check.
  These two requests leave no pending interrupt when idle. Neither can
  unwind arbitrary macros or retract moves already queued on a controller.
* `/printer/emergency_stop` requests an immediate Klipper shutdown without
  acquiring the job or G-code lock. The resident supervisor can react to
  the resulting service failure. Inspect the machine before recovery.

After a completed or cancelled print, the dashboard's **Clear File**
button sends the bare `SDCARD_RESET_FILE` script. In control mode the
bridge records the final history sample. Klipper then checks the service
instance, sample age and filename under its command lock. It refuses a
live selection, pending pause, busy lock, error state or nonzero heater
target. Clearing resets the displayed print statistics and leaves the
saved job, history and queue intact.

An acknowledgement only confirms dispatch. Verify motion, heater targets
and printer state locally. Keep an independent physical stop available.

### Per-job Box assignments

Enable `--job-mapping` with `--control` on an automatic Box profile.
Supply `consumable` on `POST /printer/print/start` or `printer.print.start`
as a JSON array or its JSON string encoding. The stock remote handler
uses this field for downloaded jobs. The bridge also accepts it on
explicit local starts. For example, `[1,0]` assigns file T0 to slot1
and file T1 to slot0, regardless of the commissioned tool order.
Use `-1` for unused tools through T15. Each used tool needs a distinct
commissioned primary lane on the first Box. Spare lanes remain under
the existing refill policy. An external spool uses no assignment.

Only the private SD copy changes. The bridge translates bare tool commands
after import, records the assignment in staged history and checks the live
profile again before dispatch. Select the first tool before motion.
Files with line numbers, missing assignments or parameterised tool commands
are refused. The usual physical tool, material temperature and directional
purge checks apply to the translated sequence. Choose compatible materials
and check the actual spools. A lane number cannot establish filament identity.
Local Studio uploads still have to pass import against the commissioned
temperatures in the original tool order. Remote Studio imports check the
requested order. Queue starts and immediate print-on-upload use the original
order. Ordinary API starts without the field use the original order.
The stock web client sends its choices separately.

### Choose Box lanes in Fluidd

For the 2.1.3 QIDI Tech dashboard, combine `--control --job-mapping`
with an automatic Box profile and a [filament catalogue](#qidi-client-library-and-materials).
Give each present spool a [current label](#box-status-and-material-labels)
with an unambiguous catalogue name, type and matching RGB colour. Open
**Jobs**, select the file, choose **Print** and check the proposed lanes
against the loaded spools. Leave the Box enabled. This path uses the
default plate of a saved archive. Use [Re-Print](#print-history) for
a previous plate and its recorded assignment.

The dashboard sees a read-only view of Box variables. The tool list
comes from bare tool commands in the prepared file. Slicer colours and
types help the dashboard suggest lanes. They cannot select tools.
Re-upload or rescan files that predate tool indexing.

The stock dialog sends one batch of `value_tN` slot choices followed
by a separate start. The first message has no filename. Only the next
start on that WebSocket can use the choices, within five seconds, for
a file revision already displayed with exactly those tools. No Klipper
variables are saved. A failed start consumes the choices. If the path,
motion counters or labels change, refresh Jobs and choose again.
With this integration enabled, a direct start from Jobs without a valid
selection fails. Queue and upload actions do not use dialog selections.

### Stock local print options

The bridge recognises [the local start parameters and flow stop route](../../docs/firmware/FIRMWARE-2.1.1.md#cloud-print-requests)
retained in 2.1.3. A local start accepts the defaults `uid=native` and
`fileurl=` and a boolean `need_extract`. Both extraction settings
use the printable bytes prepared at upload. A local `plateindex`
selects one stored plate and does not change the default. Plain G-code
uses index 1.
Remote URLs and cloud identifiers require the separate [remote start](#remote-start) configuration below.
For automatic Box jobs, see [per-job assignments](#per-job-box-assignments).

In control mode, `printer.multi_color_controller.flow_stop` and its HTTP
equivalent use the current Klippy sample and service instance to interrupt
a feed or colour operation without waiting for the upload lock. A successful
response acknowledges the request. Check the actual stop, print status and
heater targets before further action. The controller can latch a fault and
cancel the job. An idle Box or ordinary printing returns a conflict. Use
print cancellation for an ordinary job. Fault clearance stays local.

### Saved 3MF plates

Upload one `.3mf` or `.gcode.3mf` with the desired default `plateindex`
(1 if omitted). A local upload or USB import prepares each distinct
`Metadata/plate_N.gcode` under the same commissioned profile. Only
positive decimal indices of up to four digits without leading zeros
qualify. This implementation limits an archive to 36 matching plates
and 256 MiB of G-code in aggregate, both before and after conversion.
Duplicate indices, a missing default or a failed archive read prevent
replacement of the saved revision. Additional plates that fail Studio
translation or lack a single complete print lifecycle are omitted.
Check the [client list](#qidi-client-library-and-materials) for the
actual indices. The original project and unsliced models are discarded.

To inspect and then print a second prepared plate in attended control mode,
use the following requests with the same authentication as other library
operations. Verify the material, lane mapping and clearances for that plate
before starting. A list entry does not certify printability.

```http
GET /server/files/metadata?filename=pair.3mf&plateindex=2
GET /server/files/thumbnails?filename=pair.3mf&plateindex=2
GET /server/files/gcodes/pair.3mf?plateindex=2
POST /printer/print/start
Content-Type: application/json

{"filename":"pair.3mf","plateindex":"2","need_extract":true}
```

Metadata, thumbnails and print start also accept the index over JSON-RPC.
Each plate has its own byte digest, size, estimates, object flags and
previews. All share the file revision. Starts check that revision, the
selected bytes and the current print profile before dispatch. An unavailable
index fails without falling back. Copies and moves retain all prepared
plates. Replacing or deleting a file retires all its plates together.

For [touchscreen selection](#browse-on-the-213-panel), open the file
and choose a numbered plate. The [attended queue](#queue-prepared-jobs)
and [OctoPrint-compatible selection](#octoprint-compatibility) accept
`plateindex` as an independent extension. The file listing size and
requests without an index use the default plate. USB imports use
plate 1 by default. The remote HTTPS service prepares just the requested
plate without adding it to the library. Earlier libraries retain their
original selection. Re-upload the archive to index other plates or to
use explicit selection on an entry with no recorded index.

### Export a collection

In control mode send a request like this to `POST /server/files/zip`
or pass the same parameters to `server.files.zip`.

```json
{
  "items": ["gcodes/parts", "gcodes/other.gcode", "config/plus4-view.cfg"],
  "dest": "config/example.zip",
  "store_only": false
}
```

Choose files from the saved job library and the public configuration
views currently listed by the bridge. The stock 2.1.3 file manager
includes only direct files when given a directory. List subdirectories
separately. Repeated items appear once. Use an array for names containing
commas. The host checks the digest of each saved printable file. An
imported `.3mf` contributes its default G-code with `.gcode` appended
to its name. Each additional plate adds a file ending in
`.plate_N.gcode`. A name collision or damaged plate rejects the whole
export. The original project, USB media, prior archives and private
host files are unavailable through this route.

The default destination is `config/collection-YYYYMMDD-HHMMSS.zip`.
For a custom name start with an ASCII letter or digit and use only
letters, digits, dots, underscores and hyphens followed by `.zip`.
The host refuses an existing destination. Set `store_only` to true to
disable compression. A successful response has `action` set to
`zip_files` and a `destination` item with the root and relative path.
Use `GET /server/files/config/example.zip` to download and `DELETE`
on the same path to discard the archive. File list subscribers receive
creation and deletion events. Configuration views remain read-only.

Exports last for the bridge session, including with a persistent job
library. Requests accept up to 256 entries and 256 MiB of source data.
At most eight archives totalling 256 MiB can remain in the runtime
directory. Leave space for a temporary job copy during export.

### Rescan saved jobs

Send `{"filename":"parts/Cube 1.gcode"}` to `POST /server/files/metascan`
or use the same parameters with `server.files.metascan`. Use the name
relative to `gcodes/`. The response has the same fields as the metadata
query. The bridge verifies the saved printable bytes and scans the same
bounded header and footer used on upload. It commits the metadata and
previews together. The operation keeps the revision, modification time,
queue tickets and G-code intact. A failed integrity check or a replaced
revision leaves the current metadata alone. The bridge needs space for a
temporary print copy and denies changes to mounted USB jobs.

A 3MF rescan checks every prepared plate before committing any changes.
It preserves the default selection, object flags and archive artwork
and returns the default plate's metadata. Studio translation
can remove source comments. The bridge retains stored fields and
previews that cannot be regenerated from the translated commands.
Upload the original again to recover missing source-only information.

### Batch removal

The [stock file manager](../../docs/firmware/FIRMWARE-CHANGES.md#cloud-printing-and-status-transport)
in 2.1.3 accepts either a single file or a list on the batch route.
The bridge returns the ordinary file change for one string, or
`{"status":"batch_completed","details":[...]}` for an array.
The bridge uses one transaction. Missing, active, queued, duplicate or
read-only entries reject the whole batch, including preview deletion.
Connected clients receive a change notification per file after commit.
Refresh the listing after a disconnect during a large batch.

### Remote start

The [stock download contract](../../docs/firmware/FIRMWARE-2.1.1.md#cloud-print-requests)
accepts a URL, filename, plate, job identifier and consumable list at the
normal start endpoint. The independent bridge implements this branch for a
single trusted HTTPS service. It is off by default. No QIDI binary, vendor
token, account or automatic network discovery is involved.

Only enable this on a supervised, commissioned bench. Anyone with control
access can cause movement and heating. Trust the entire download origin
to serve reviewed printer programs, including files uploaded by its other
users. Use a dedicated origin. The bridge checks transport and job format
but cannot establish whether a program is safe for a physical printer.
Prepare the printer and verify the starting position just as for a local
job. Start with the [private library](#retaining-jobs-across-sessions)
and [authenticated loopback connection](#connection) described below.

```sh
python3 -I -B /usr/local/lib/plus4-handover/slicer.py --control \
  --library "$HOME/plus4-jobs" --job-origin https://jobs.example
```

Replace the example origin with the trusted service, including its port
if needed. Supply an origin only, with no trailing slash. Use `--job-ca`
for a private CA certificate file. The default is system trust. The bridge
requires a matching hostname, HTTP 200 and a fixed length up to 256 MiB.
It never follows redirects or forwards the bridge API key. Give the
bridge a direct HTTPS URL. Treat signed URLs as credentials and send
them only in the authenticated request body.

For example, submit this JSON to `POST /printer/print/start` or as the
`params` of `printer.print.start` for an already commissioned two-tool Box.

```json
{
  "filename": "sample.3mf",
  "fileurl": "https://jobs.example/slices/sample.3mf",
  "uid": "example-72",
  "plateindex": "2",
  "need_extract": true,
  "consumable": [0, 1]
}
```

- The UID is a new 1–128 character identifier containing letters,
  digits, dots, hyphens or underscores. Reserve `native` for local jobs.
  An accepted ID is consumed in the selected library, even on failure or
  process exit. Restarting never repeats a request. Inspect the printer
  before submitting a new ID. Changing libraries also changes the ledger.
- The filename is a label with no directory. Plain G-code uses index 1.
  A 3MF job uses the selected one-based plate and requires extraction.
  Only the prepared G-code reaches the private runtime. Downloaded files
  do not replace or enter the local library.
- Supply the commissioned primary slot numbers in tool order, beginning
  with T0. Omit `consumable` for an external spool. A trailing `-1`
  denotes an unused position. The default refuses changes to that order.
  [Per-job assignments](#per-job-box-assignments) can change the order for one print. Automatic
  spare selection and all existing feed and change checks remain active.
- `ok` acknowledges admission. Read `GET /server/cloud/job` or
  `server.cloud.job` for the last transfer of this session. A live client
  receives `notify_slice_download_print` with `jobState`, `uid`,
  `filename`, `plateIndex`, `timestamp` and `progress`. Intermediate
  `downloading_N%` events can coalesce. `started` indicates a Klipper
  acknowledgement, including an initial automatic feed, and `failed`
  includes `failCause`. Verify actual progress through `print_stats`.
- Each transfer event is followed on the same authenticated WebSocket by
  `notify_cloud_job_state`. [QIDIStudio reads the nested `params[0].data`](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1909-L1913)
  and [displays progress or an error](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1327-L1379).
  The bridge sends `downloading` with a percentage string, `started` with
  `100%` on acknowledgement or `ERROR` with a local failure description
  in `progress` and `failCause`. This additional summary omits the URL,
  job ID and filename. Both events share a queue entry until delivery.
  These states describe the local transfer. They do not track remote slicing.
- The bridge handles one transfer at a time. It checks for interruption
  at read and staging boundaries, sets a ten-minute deadline and rechecks
  the service, profile, motion and print state before submission.
  `printer.print.cancel` or `CANCEL_PRINT` stops a pending download.
  A cancellation crossing the final submission invalidates older start
  samples in Klipper. Once dispatched, ordinary cancellation applies.
  Always verify the result before approaching or restarting the machine.

#### Reconnect to an active remote job

Use `--reconnect-job` on both bridge launches to recover the last accepted
remote transfer after the bridge exits. This requires `--job-origin`,
`--control` and the same private `--library`. Authenticate with the new
bridge key. Read `/server/cloud/job` again after reconnecting. The bridge
preserves the original `started` timestamp and plate number without
sending another download notification. Preview images remain in memory
and are lost when the bridge exits.

The print service must still be ready and printing or paused on the same
staged file. Its instance, job UID, request ledger, active history revision,
origin, loaded CA certificates and Studio import setting must match. When
[broker commands](REPORTING.md#broker-job-requests) are enabled, the
broker binding must also match. Reconnection records only the UID,
revision, acknowledgement time and a digest of the connection settings
in the library. It never saves the signed URL or broker password.

No download, start or resume command runs at startup. If the bridge exits
before recording acceptance, the library write fails or a match is missing,
use local controls and check the printer. An empty transfer status does
not mean the printer stopped. Reconnection cannot resume an interrupted
print after a host or Klipper restart.

The [reporter](REPORTING.md) uses the remote job UID when Klipper
selects the exact staged file. Use [broker job requests](REPORTING.md#broker-job-requests)
for opt-in MQTT control. The bridge excludes download URLs from status
notifications and acknowledgements. The local TLS fixture and packaged
printer replays exercise this contract without connecting to QIDI.
Vendor account provisioning and end-to-end client acceptance remain open.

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
Send `X-Api-Key` with every HTTP request. A WebSocket can also authenticate
using the identification message below. Never forward the Klippy socket or expose this HTTP
listener on a public interface. Stop with Ctrl+C. By default the inbox
and key expire on normal exit. Restart after a service change and
configure the new key.

### QIDI local discovery

Keep the [SSH tunnel](#connection) running. The optional standalone
[discovery helper](discovery.py) runs from the checkout on the **slicer
workstation**. It does not start with the printer, open a remote HTTP
listener, contact a printer or need the API key. Use only on an isolated
bench network. Replace the example address and prefix with those of the
workstation interface the slicer uses for its broadcast.

```sh
python3 -I -B unofficial/handover/discovery.py --interface 192.168.12.5/24 --name Bench-4
```

Open network lookup in the physical printer dialog within two minutes.
The helper answers the local workstation's query with `127.0.0.1`.
Check the selected address **before** entering the API key. Discovery is
unauthenticated. Other devices can also answer. The packet has no HTTP
port, so set `127.0.0.1:10088` explicitly if the dialog shows only the IP.
If the OS does not deliver local broadcasts, enter that address manually.
The key and all bridge permissions still apply. Ctrl+C stops discovery
early and leaves the tunnel alone.

For an existing access-controlled gateway on the isolated network, run the
helper there with its private address/prefix and add `--client 192.168.12.17`
for one different workstation on the same subnet. This advertises the
gateway's address. The gateway must already provide the authenticated
endpoint and preserve the bridge's loopback Host and origin checks.
The helper does no forwarding. Do not expose the bridge to the LAN.

The listener binds UDP 8989 on all IPv4 interfaces to receive broadcasts
and filters by source IP. That filter is not authentication. The helper
sends at most two unicast replies per second. It recognises the nine-byte
[QIDIStudio request](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/Utils/Udp.cpp#L741-L742)
and the 72-byte
[QIDISlicer request](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/src/slic3r/Utils/Udp.cpp#L694-L696).
It ignores padding and uses the seven-field layout found in the 2.1.3
`udp_server` with a
[legacy name and model](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/Utils/Udp.cpp#L808-L836)
and the address in the third field. No serial number, MAC, account or
key is sent. Discovery does not register a device or pair a cloud account.

#### Bonjour lookup with a port

For the OctoPrint network lookup, use `--bonjour-port` with the actual
HTTP port of the existing tunnel or gateway. This selects a separate
two-minute listener on UDP 5353. For a tunnel on the workstation, run

```sh
python3 -I -B unofficial/handover/discovery.py --interface 192.168.12.5/24 --name Bench-4 --bonjour-port 10088
```

Verify that the resulting entry points to `127.0.0.1:10088`. Use
`--client` only with an existing gateway as described above. If UDP
5353 is busy or the host does not deliver local multicast, use legacy
lookup or enter the endpoint manually. Leave the system discovery
service running.

The helper joins `224.0.0.251` on the specified local interface. Only
the exact `_octoprint._tcp.local` PTR question with class ANY from the
selected address receives a unicast response. The response contains
the service name, advertised IPv4 address, port, root path, model and
OctoPrint compatibility version. Records have a ten-second lifetime.
There are no unsolicited announcements, hostname resolver or forwarding
service. The same source filter, response limit and authentication
precautions as for legacy lookup apply.

The [QIDIStudio question](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/Utils/Bonjour.cpp#L498-L537)
and [QIDISlicer question](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/src/slic3r/Utils/Bonjour.cpp#L490-L530)
use the same packet. QIDISlicer can share UDP 5353 with the helper on
Linux. Other operating systems can restrict simultaneous listeners.

### JSON-RPC and live status

The bridge accepts [Moonraker JSON-RPC](https://moonraker.readthedocs.io/en/latest/external_api/introduction/)
at `POST /server/jsonrpc` with the API key header and JSON content type.
HTTP and live sessions use the same file, queue, history, printer control
and object query handlers. File contents still use HTTP uploads and
downloads. Messages accept named parameters, up to 64 KiB and batches
of up to 16 calls. A batch executes in order without rollback. Send a
request ID for each command so its outcome is visible.

The optional `/websocket` transport uses the Python
[websockets protocol layer](https://websockets.readthedocs.io/en/stable/howto/sansio.html).
The bridge loads it only on upgrade. Tests cover version 16.0 with Python
3.12 and an isolated Python 3.7.17 replay with version 11.0.3. The library
is separate from the firmware. For a recent bench Python, create a
dedicated environment on the host before running the bridge.

```sh
python3.12 -m venv "$HOME/plus4-bridge"
"$HOME/plus4-bridge/bin/python" -m pip install websockets==16.0
"$HOME/plus4-bridge/bin/python" -I -B /usr/local/lib/plus4-handover/slicer.py
```

Connect to `ws://127.0.0.1:10088/websocket` over the same tunnel. Use
`127.0.0.1` or `localhost` as the host. Browser origins must match that
host and port. Send the key in the upgrade header or authenticate within
ten seconds using `server.connection.identify` with `client_name`,
`version`, `type`, `url` and `api_key`. The API key is never accepted in a URL.
Never store a key in client source or a shared log.

For example, send this after authentication to request an initial snapshot
and [subscribe to status](https://moonraker.readthedocs.io/en/latest/external_api/printer/).

```json
{
  "jsonrpc": "2.0",
  "method": "printer.objects.subscribe",
  "params": {
    "objects": {
      "print_stats": ["filename", "state"],
      "display_status": ["progress"],
      "extruder": ["temperature", "target"]
    }
  },
  "id": 1
}
```

A new subscription replaces the previous one. Use an empty `objects`
map to unsubscribe. The bridge samples every half second, sends changed
fields through `notify_status_update` and publishes
[notifications](https://moonraker.readthedocs.io/en/latest/external_api/jsonrpc_notifications/)
for file and queue changes. Refresh the catalog and resubscribe after
a disconnect. Four live connections may run at once. A slow consumer
can be disconnected when its notification buffer fills.

For single live print starts and homing requests the connection remains
available for emergency stop. Another start or home on that session
is refused while the first is pending. Batch requests remain sequential.
Identified Fluidd and QIDI Tech sessions get a follow-up status update
after an isolated change so the client redraws even when the printer is quiet.

### Klipper connection events

Authenticated WebSocket sessions receive `notify_klippy_shutdown`,
`notify_klippy_disconnected` and `notify_klippy_ready` when the bridge
observes a transition. The event names follow the 2.1.3 Moonraker
registrations in `server.py`. Stock Moonraker can omit `params` when
there are no arguments. The bridge sends `"params": []` because
[QIDIStudio checks that the field exists](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1867-L1910)
before updating its device view or requesting a new subscription.

Check `server.info` for the initial state. A reachable Klipper in
shutdown still reports `klippy_connected: true`. An unavailable status
socket reports `klippy_connected: false` and `klippy_state: "disconnected"`.
This indicates loss of communication. Check the printer before retrying
an operation. No command is replayed on reconnect.

The bridge keeps the client connection and subscription across temporary
loss of the private Klippy socket. If the **same service instance**
returns, the next successful status update includes all requested fields.
A new instance requires restarting the bridge and using its new key.
The old bridge cannot adopt a replacement service. Monitoring is sampled,
so brief changes between observations may go unseen.

### Agent events and service status

An authenticated WebSocket can identify once. In `--control` mode use
`type: "agent"` and a unique `client_name` to send events. The name,
version, type and URL become public to all authenticated listeners.
Keep credentials out of these fields. `server.extensions.list` or
`GET /server/extensions/list` returns the current `agents` array.

| WebSocket method | `notify_agent_event` payload in `params[0]` |
| --- | --- |
| Agent identification | `agent`, `event: "connected"` and public client metadata in `data` |
| `connection.send_event` | `agent`, `event` and optional `data` |
| `printer.connection.send_event_to_all` | `event` and optional `data` without the sender name |
| Socket close | `agent` and `event: "disconnected"` |

Both event methods return `"ok"` for local acceptance. Send a printable
event name up to 128 characters and at most 16 KiB of encoded event
detail. The bridge reserves the two lifecycle names. Local notifications
include the sender. [MQTT forwarding](REPORTING.md#agent-broadcasts)
requires separate configuration. Agent names are client claims. Never
use these messages as permission to start a job or operate hardware.
The bridge does not register arbitrary remote methods.

For a request and reply, explicitly enable a trusted method with
`--control --agent-request fixture:status`. Each repeated option grants
all authenticated control clients one exact agent and method pair.
Use `POST /server/extensions/request` or `server.extensions.request`
with `{"agent":"fixture","method":"status","arguments":{"slot":1}}`.
Optional arguments may be an object or array. Only the named agent
receives the JSON-RPC request on its registered socket. Its reply must
echo the bridge request ID. The caller receives the result under its
original ID. Keep requests and replies under 16 KiB. The bridge accepts
up to eight pending requests and waits five seconds. A timeout or
disconnect can leave the outcome unknown. Avoid sending credentials,
commands for equipment or other sensitive data to client-claimed names.
The [WebSocket tests](../tests/test_slicer.py) exercise reply isolation
with simulated agents. The interface follows the
[Moonraker extension handler](https://github.com/Arksine/moonraker/blob/master/moonraker/components/extensions.py).

See [local broker controls](REPORTING.md#local-broker-controls) for
separate opt-ins for connection changes and MQTT topic access.

A live query of `server.mqtt.mqtt_status` or `machine.timelapse.get_settings`
also starts tracking that service on the connection. Changes arrive as
`notify_moonraker_status_update` with `[changes, monotonic_seconds]`.
The tracked fields are `mqtt.status` and `timelapse.enabled`. This is
independent of `printer.objects.subscribe`. The subscription trigger is a
bridge convention. The [stock research](../../docs/firmware/FIRMWARE-2.1.1.md#local-moonraker-and-agent-integration)
establishes the message format. The stock live trigger remains unverified.

### Live print phases

The commissioned companion registers a Klipper object called
`print_stats_manager` alongside `print_stats`. Read it through
`printer.objects.query` or subscribe to `main_status` and `sub_status`
like the [QIDIStudio device view](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L904-L930).
The companion derives display phases from preparation, SD temperature
waits, Box feeding, recovery, material changes and the active job.

| Operation | Example main status | Example sub-status |
| --- | --- | --- |
| Cold preparation | `meshing` | `Probing` |
| Bed or chamber wait | `bed_heating`, `chamber_heating` | `Heating` |
| New material warming or cooling | `extruder_heating`, `extruder_cooling` | `Heating`, `Cooling` |
| Replacement and purge | `filament_load`, `purging` | `Loading`, `Purging` |
| SD printing or pause | `printing`, `pausing` | `Printing`, `Paused` |

Use `print_stats.state`, `webhooks.state` and the operator's guard and
heater checks for actual machine state. The phase labels cannot establish
readiness or authorise any action. For example, a stopped job can show
`ready` with `Stopped` because the stock phase vocabulary has no error
state. `current_step` counts changes to the sub-status made through
`SET_PRINT_SUB_STATUS`. Repeating a message keeps the count. A change
to the main phase or its message through `SET_PRINT_MAIN_STATUS` resets
it. Popping resets the count only when the main phase changes. Service
phases that temporarily take priority show zero. The counter is for
display and does not measure physical probe or motor progress.

Trusted local macros can use `SET_PRINT_MAIN_STATUS MAIN_STATUS=homing
SUB_STATUS=Homing`, `SET_PRINT_SUB_STATUS SUB_STATUS=Probing`,
`PUSH_PRINT_STATUS` and `POP_PRINT_STATUS`. The [implementation](print_status.py)
accepts the 24 stock phase names. A main change clears the message by
default. `KEEP_SUB=1` retains it. As in 2.1.3, popping restores the saved
main phase while retaining the current message. Both saved lists are
available as `main_status_stack` and `sub_status_stack`. The companion
limits nesting to 32 and messages to 128 printable characters. A new SD
selection or a change between active and inactive state clears overrides
and stacks. Active service operations and pauses take priority over labels.
The bridge does not expose arbitrary status writes.

### QIDIStudio plate previews

The [device view](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L938-L956)
uses `print_stats.filename` and `print_stats.plateindex`. Both come from
the revision selected at dispatch. Query or subscribe to either field
independently. The plate number is a string, with `"1"` for plain G-code.
Authenticated clients can request the following PNGs.

| Path | Selection |
| --- | --- |
| `/server/files/.temp/plate_2.png` | Plate 2 of a printing or paused 3MF job. Substitute the selected plate number. |
| `/server/files/.temp/plate_.png` | The printing or paused plain G-code job. |
| `/server/files/gcodes/.thumbs/part.gcode/plate_2.png` | Plate 2 of the saved file `part.gcode.3mf`. The [library view](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L2232-L2244) strips the final `.3mf`. For `part.gcode` use `part.gcode/plate_1.png` under the same prefix. |
| `/server/files/gcodes/.thumbs/folder/part.gcode/plate_2.png` | The [Studio path parser](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L2007-L2016) keeps the folder after `/gcodes/`. A basename alone must match a unique file for this plate. |

These paths return the first indexed PNG for the requested plate. When
only JPEG artwork exists and Pillow is installed, the bridge decodes
the first indexed JPEG on request and returns a PNG at the same
dimensions. The standard thumbnail API still serves the original bytes.
Unavailable or ambiguous matches return 404, including a replaced upload
whose original preview is gone. A remote start retains one preview in
memory for the selected revision until the next accepted remote request
or bridge shutdown. It adds no job to the local library.

### Model configuration

Authenticated clients can read `GET /server/mqtt/model_config` or
`server.mqtt.model_config` without arguments. This works with a read-only
bridge and no broker. Use `--model-config /path/to/Plus4.json` once per
**public** resource. Every authenticated client can read the entire
contents. Never supply a private profile, a credential file or job data.

For example, providing `Plus4.json` containing `{"sizes":[0.4]}` gives
`{"result":{"Plus4":{"sizes":[0.4]}}}` over HTTP. This example only
illustrates the envelope. Clients determine the required model fields.
Without files the result is `{"error":"model_config directory not found"}`.
The snapshot does not change printer configuration or print limits.

The bridge reads up to 32 named regular UTF-8 JSON files totalling
256 KiB at startup. Use distinct filename stems of up to 96 ASCII
characters beginning with a letter or digit. Spaces, periods, underscores,
plus signs and hyphens are also allowed after the first character.
The name `error` is reserved. A model cannot be the same file as a configured
MQTT, notification or device report profile, even through a hard link.
Symlinks, duplicate JSON keys, non-finite numbers and excessive nesting
prevent startup. Restart the bridge to
replace this snapshot. [Broker access](REPORTING.md#model-configuration-replies)
requires a separate option.

### QIDI client library and materials

Use authenticated GET requests without parameters or the corresponding
JSON-RPC method with dots in place of slashes. These views work in
read-only mode. The independent bridge answers from local data without
running the stock agent.

| Path | Result |
| --- | --- |
| `/api/qidiclient/files/list` | Prepared files under `/gcodes`, including indexed USB jobs, plate indices, estimates, material comments and thumbnail dimensions and byte counts |
| `/api/qidiclient/files/stats` | File and plate counts, counts by extension, total estimated seconds and whole grams |
| `/api/qidiclient/config/offical_filament_list` | Material, temperature, colour and vendor tables keyed by numeric ID, when configured |

The [Studio reader](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L2204-L2231)
receives one file with a string `plate_count` and a numerically ordered
`plates` array. Time and weight estimates are summed across the prepared
plates of each file. The file-level thumbnails and `print_objects` refer
to the default plate. Use a [plate-specific query](#saved-3mf-plates)
for the others. `print_objects` reports the plate's `identify_id`, `name` and `skipped`
values from `Metadata/slice_info.config`. The importer follows the
[QIDIStudio exporter](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/libslic3r/Format/qds_3mf.cpp#L9132-L9308)
and the 2.1.3 `xindi` file listing (lines 133733–133820). It accepts
a single UTF-8 document of up to 256 KiB without a DTD, comments
or CDATA, one matching plate and up to 256 distinct positive
object IDs. Missing, ambiguous or invalid metadata and plain G-code
produce an empty list. Use the same limits for USB imports, which select
plate 1.

Archive skip flags describe the slicer's saved selection. They do not
send commands or alter the G-code. For an active job, check the live
`exclude_object` status and use [manual controls](#manual-controls).
Display weight is
truncated to whole grams per file. Unknown estimates contribute zero.
Re-upload older entries to capture newly supported slicer comments.

To enable the catalogue, pass `--filament-catalog /path/to/officiall_filas_list.cfg`
to the bridge. Use a local INI file of at most 64 KiB intended for
sharing with authenticated clients. The bridge snapshots it at startup,
checks fields and publishes a normalised read-only copy under
`/server/files/config/officiall_filas_list.cfg`. Blank numbered slots
keep their positions and are omitted from JSON. No temperatures in this
file set heater targets, authorise drying or override commissioned limits.
The original 2.1.3 file is not included.

The 2.1.3 extension module has the same digest as
[2.1.1](../../analysis/firmware/2.1.1/native-components.csv).
The three GET handlers delegate to the stock display agent. Its
`getAllFilesInfoAsJson`, `getFilesStatistics` and `getOfficalFilamentList`
routines establish the field names and types. Virtual paths, selected
plate handling and missing values here are local conventions.

### Box status and material labels

Assigned labels stay local unless the bridge explicitly enables
[MQTT material sharing](REPORTING.md#share-assigned-material-labels).

A commissioned printer with Box 1 supplies the following views through
`printer.objects.list`, `printer.objects.query` and WebSocket subscriptions.
For example, request
`GET /printer/objects/query?box_extras&multi_color_controller&box_stepper%20slot1`.

| Object | Source and interpretation |
| --- | --- |
| `box_stepper slot0` through `box_stepper slot3` | Active-low `runout_button`. Zero indicates a present spool. An unavailable sample is null. |
| `box_extras` | Four Box records, of which only the first can be online. Includes independent inlet and path switch readings, motion edge counts and the slot labels. The inlet uses the enabled switch as a presence sensor. |
| `multi_color_controller` | The [13 controller fields](../../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md#what-a-status-client-sees), including a flattened Box dictionary. For instance, `box0_filament_info_1_color_rgb_str` holds the colour list for lane B. |

With [`--box-environment`](README.md#box-and-panel-options), the bridge also
reports `aht20_temp` and `aht20_humidity` from `aht10 box1`. Both fields
are null when either reading is missing or invalid or the pinned driver
reports its two-zero initial or failure state. The two thermistors are
available as `temperature_sensor heater_temp_a_box1` and
`temperature_sensor heater_temp_b_box1`. The native sensor callbacks
supply the measurement times. A probe reading expires after 1.5 seconds.
The AHT2X reading expires two seconds after its reporting interval
(normally 30 seconds). A failed or uncalibrated AHT2X reading clears
both air measurements. Status queries then return null readings.

QIDIStudio's [number reader](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L641-L675)
ignores nulls when it [updates the Box display values](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1080-L1088).
An old reading can therefore remain visible after a sensor fault. Check
the [climate alert](#printer-announcements) before relying on a value.
There is no substitute reading. Even zero humidity would be interpreted
as the [driest level](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/DeviceCore/QDSMachineBridge.cpp#L190-L203).

Check `plus4_handover.box_environment.sensors` on the local operator
socket. The keys `air`, `a` and `b` report `pending`, `ok`, `invalid`,
`stale` or `offline`. Repeated queries do not renew the sample.
These checks do not qualify the sensors for dryer control.

The remaining drying fields are unknown on live hardware. See the
[stock dryer request replay](#stock-dryer-request-replay) for the two
command formats and their simulated status.

A feed or withdrawal can select an `operation.active_slot` before a
load is verified. The idle operation uses `slot16`. A `loaded_slot`
requires an armed, unlatched guard, presence on that lane and both
path switches occupied. Otherwise it is null. `last_load_slot` records
the last verified observation in this bridge session. These distinctions
follow the [observed stock schemas](../../docs/firmware/FIRMWARE-2.1.1-LIVE-REVIEW.md#exact-live-box-schemas-and-a-slot-state-distinction).

The views are generated only for clients. The independent guard and
panel continue to read the native sensors. The base `box_v1` adapter exposes
441 keys in `multi_color_controller.box`. Each Box contributes 107,
including the original `test_date` spellings and indexed counter arrays.
Five `buffer_*` keys and eight shared fields complete the dictionary.
Labelled colour lists stay intact. To clear a discarded label, the
`multi_color_controller` view sends `[""]` for the colour. The nested
`box_extras` data keeps an empty list. The
[QIDIStudio reader](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L705-L723)
keeps its previous colour when a list is empty. For the
[external spool](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1127-L1139)
the bridge also clears name, type, vendor, identifier and temperature
ranges explicitly. The cleared ranges are display placeholders and
cannot set heater targets.

The layout follows the
[captured nested schema and field count](../../analysis/firmware/2.1.1/live-runtime-summary.json)
and the 2.1.3 `BoxAdapterV1.get_status`, `_flatten_boxes_and_buffer`
and `_flatten_into` routines.

Some values are fixed compatibility fields in the stock V1 adapter.
The 2.1.3 `box_extras.so` module initialiser sets `_COMPAT_BUFFER_STATUS`,
`_COMPAT_TEST_DATE` and `_COMPAT_ZERO_COUNTS`. Its `BoxExtras.__init__`
slot generator sets the numeric vendor, type and temperature to 1.
`_build_empty_box_status` initialises `filament_inserted_N` to zero.
`_build_boxes_status` updates `box_inserted_N` from the lane switch.
The bridge mirrors these defaults in both client views.

| Field | Interpretation |
| --- | --- |
| `buffer` | Zero ADCs, false photo flags and an empty version are placeholders. |
| `limit_load_change_count`, `limit_4in1_change_count`, `test_date` | Zero arrays and fixed diagnostic strings. Read `plus4_box box1.lane_changes` for live spool changes. |
| `filament_inserted_N` | Fixed zero. Check `is_online` and `box_inserted_N` for actual lane presence. The shared path switch cannot identify a lane. |
| `slots[].vendor`, `type`, `temp` | Fixed legacy values. Read `filament_info` for assigned material labels and display temperatures. |

These fields cannot authorise motion, heating or a recovery. Missing or
invalid input never counts as an online Box. Dryer targets and timers
remain null. The controller returns an empty `box_warning_info` list as
in the stock V1 status constructor. Use `plus4_box_guard` for faults and
the local service status for recovery. Rotating RFID scans and the stock
scheduler remain incomplete.

#### QIDIStudio Box activity

On a WebSocket identified through `server.connection.identify` as
`type=desktop` and `client_name=QIDIStudio`, query or subscribe to
`multi_color_controller.box`. The bridge adds two integers per Box,
giving 449 keys. Other clients keep the base dictionary. To include the
same fields for clients without identification, run the slicer bridge
with `--studio-box-status`. This applies to all its HTTP, WebSocket and
[configured MQTT clients](REPORTING.md#box-subscriptions). It works in
read-only mode and is independent of the slicer profile.

| Field for Box 1 | Meaning |
| --- | --- |
| `box0_flow_state` | 1 for forward feeding, 2 for withdrawal or ejection, 3 for a stationary RFID read, 0 otherwise. |
| `box0_error_status` | 1 for a controller or feed fault, an unexpected guard release or loss of a previously observed Box. Otherwise 0. |

Faults clear the movement indication. A supervised path release during a
lane change can leave the guard latched while the controller loads the
next spool. The display checks phase, lane and reason before reporting
a fault. The guard itself remains in control. Heating, cutting, purging
and extruder-only tail removal have no lane drive indication. The three
unused Boxes receive explicit zeros so an old value cannot win priority.

The [QIDIStudio reader](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1080-L1118)
consumes these fields. Its [status calculation](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/DeviceCore/QDSMachineBridge.cpp#L396-L434)
maps any nonzero error to unknown before considering flow. The bridge
uses a local fault flag. The released application's identification
message and rendering still need verification.

#### Refill groups

Query `box_extras.auto_refill` or `multi_color_controller.box.auto_refill`
to display matching spools. Both return an ordered list. For example,
two present spools with the same full preset name and colour produce

```json
[{"type":"Example Sample PLA","color":"#123ABC","slot":["1B","1D"]}]
```

The `type` field is the full `filament_str`, including the vendor.
Two different presets named as PLA by `filament_type` need not match.
Slot names use the one-based Box number and lane A through D. Groups
and members follow physical lane order. The bridge requires current
labels with a name and colour and omits groups with fewer than two
members. Removing a spool, replacing it between polls or losing the Box
invalidates its label. A manual label can still be wrong.

These are display groups. A match neither enables automatic reload nor
changes the [commissioned spare plan](README.md#automatic-spare-lanes).
The independent host leaves unlabelled lanes ungrouped even if their
empty compatibility fields compare equal.

The [unchanged Box V1 module](../../docs/firmware/FIRMWARE-2.1.3.md)
checks `is_online`, joins `slots` to `filament_info` by index and
checks `box_inserted_N`. In the 2.1.1 decompilation, `_build_auto_refill`
uses cached tuple 52 for `filament_str` (39494) and reads `color_rgb_str`
(39627). The output loop keeps groups of at least two, unwraps single
colours and emits `color`, `type` and `slot` (38665–38783).
`_slot_label` formats the number and letter (43515–43764).

#### Automatic reload

With `--control` and [commissioned spare lanes](README.md#automatic-spare-lanes),
the bridge accepts [QIDIStudio's automatic filament switch](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L125-L135)
through `printer.gcode.script` or `POST /printer/gcode/script`.
Send `SET_ENABLE_AUTO_RELOAD ENABLE="0"` to disable spare substitution
or `SET_ENABLE_AUTO_RELOAD ENABLE="1"` to allow it. Queries and
subscriptions report [the integer flag](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1159-L1161)
as `multi_color_controller.auto_reload_detect`. It is zero without a
spare plan. The switch cannot assign lanes or enable an uncommissioned
active runout route. It issues no feed, heat or motion commands.

Use a cold, stationary printer with no job selected, a disarmed guard,
a clear path and stable Box inputs for at least two seconds. The
resident service saves the preference under `/var/lib/plus4-box` using
the commission digest. A new commission uses its own initial policy.
Restoring an earlier commission also restores its saved choice. A
malformed record disables substitution. After a storage failure,
check the directory and reapply the setting successfully before a
restart. A previous value may still be on disk.

#### Stock dryer request replay

**Offline only.** Run `python -m unofficial.handover.drying < samples.jsonl`
from the repository root. The [session controller](drying.py) accepts one
stationary Box 1 cycle. No line is sent to G-code, the printer or a broker.
The live bridge does not accept dryer starts. The retained setup can
[check fan outputs](README.md#retained-box-fan-checks) but has no verified
airflow signal or qualified thermal cutoff.

Use the [dryer replay format](../box/README.md#dryer-replay) with a
`script` string in place of `action` on the first and stop samples.
Include `plus4_handover.instance`, the four `lane_changes` counters,
`motion_edges`, the independent Box and climate readings, both probes
and the job, pause and virtual SD state. Supply fresh feedback at least
once every two seconds. A separate `{"now":5}` checks an elapsed deadline.
`{"action":"power_lost"}` ends the cycle. Start a new process for a new
cycle. The [executable examples](../tests/test_drying_session.py) use
synthetic samples and exercise both formats.

| Source | Start script in JSON | Stop script in JSON |
| --- | --- | --- |
| Panel | `"ENABLE_BOX_DRY BOX=1 END_TIME=2 TEMP=40"` | `"DISABLE_BOX_DRY BOX=1"` |
| QIDIStudio | `"SAVE_VARIABLE VARIABLE=BOX_DRYING_ROLL_ENABLE VALUE=0\nBOX_START_DRYING BOX=1 TIME=2 TEMP=40"` | `"BOX_STOP_DRYING BOX=1"` |

The stock 2.1.3 `xindi` export builds an absolute display deadline from
whole hours and sends the hour count to the controller (95092–95129).
It checks the deadline at 94972–95059 and sends stop at 95138–95157.
The [desktop event](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/DeviceCore/DevDryer.cpp#L280-L291)
uses a one-based Box number. The
[dispatcher](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L95-L111)
sends a single two-line start. Replay accepts only rotation off and
never interprets the first line as a general variable write.

The simulation accepts 1–24 hours at 30–50 °C. These are model bounds.
Timing starts at submission and includes warm-up. The public
[desktop fields](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1082-L1088)
include `dry_state`, `box_target_temp` and `end_time`. Despite its name,
`end_time` carries [minutes remaining](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/DeviceCore/QDSMachineBridge.cpp#L498-L516).
Replay rounds a partial minute up and clears all three values when
heating ends. The separate `phase` and `fans` fields distinguish cooldown
from completion. A repeated start, changed printer or spool, intervening
movement, missing feedback or a thermal fault prevents automatic restart.
Tests compare nested and flattened client fields through the same
projection used by MQTT. No physical heating or rotation is exercised.

### Standalone Box controls

With `--control --manual` and the [standalone route](README.md#standalone-box-loading-and-unloading),
all authenticated bridge clients can use [QIDIStudio's local Box commands](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L196-L213)
via `printer.gcode.script` or `POST /printer/gcode/script`. Use a cold,
stationary, homed, trammed and meshed printer with no selected file.
Check for stable Box inputs. The following examples use lane B.

| Script | Operation |
| --- | --- |
| `LOAD_FILAMENT_CONTROL SLOT=1` | Load the commissioned lane. If another lane is guarded, this also authorises cutting and withdrawing that strand first. |
| `UNLOAD_FILAMENT_CONTROL SLOT=1` | Cut and withdraw the guarded lane. The spool remains in the Box. |
| `EJECT_FILAMENT_CONTROL SLOT=1` | With a [measured eject limit](README.md#eject-a-box-spool), reverse a parked lane until the lane switch clears. **If this lane is guarded, this first authorises the full heated unload and cut.** |

Supply one decimal slot from 0 to 3. A duplicate load, a different
unload lane or an uncommissioned slot is refused. Ejection requires a
lane listed in `plus4_handover.colour.eject_slots` and refuses a different
guarded lane. External slot 16 is unsupported. A successful reply accepts the
operation for execution on the printer. **Closing the client does not
cancel it.** Follow `multi_color_controller.operation`,
`print_stats_manager`, `box_extras.loaded_slot` and the local
`plus4_handover.colour` status. A load is reported only after completion.
To interrupt the operation use [flow stop](#stock-local-print-options)
or `printctl.py abort-change --yes`. Queued moves may still finish.

#### Read a stationary spool

The [QIDIStudio refresh action](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L217-L221)
sends `READ_RFID SLOT=1` for lane B through `printer.gcode.script`.
Use a single decimal slot from 0 to 3. This requires a measured
[reader map](README.md#box-and-panel-options), `--control --manual` and
the [filament catalogue](#qidi-client-library-and-materials). The bridge
advertises the command in G-code help only when configured.

Use one stationary, authorised spool on the selected reader with no other
tag in range. Leave the paired lane empty. The other reader can have
spools. The mapping and lane switches cannot prove which tag is in range.
The printer must be cold, idle and disarmed with no file selected, a clear
path and inlet, and stable Box inputs. The host issues two reads under the
Klipper command lock. It checks the original selection, tool timestamp,
guard, switches and counters around both reads. The complete replies must
agree. Manual mode never rotates, retries, writes tags or schedules reads.

During the two reads, the selected lane sets `read_rfid_state` to 1 in
both `slots` and `filament_info`, including their flattened equivalents.
QIDIStudio [uses that flag with material presence](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/DeviceCore/QDSMachineBridge.cpp#L341-L355)
to indicate which spool is being read. A changed insertion counter or
loss of the stationary path clears the indication. A single WebSocket
command leaves subscriptions responsive during the scan. A quick scan
can finish between polls. Check the command result and `info_from_rfid`
for the outcome.

The bridge receives only the material and palette numbers. It uses
catalogue vendor 1 by [retained protocol convention](../../analysis/github-releases/qidi-klipper-1.7.0-box-source/box_rfid.py).
This does not authenticate a manufacturer. Blank or unknown entries fail.
With optional `--filament-presets`, an exact vendor and name match adds
the preset ID. Otherwise the ID is empty. Temperature ranges are catalogue
labels only. The nested and flat views set `info_from_rfid` to 1. A
manual label replaces the tag label. A rescan discards the previous tag
label. A lane change or offline Box clears it. A bridge restart discards
manual labels and can recover a current automatic reading from Klippy.
Moving just a tag may leave every lane switch unchanged. Recheck the
physical spool before printing. No scan can change the commissioned
material, tool, temperature, drying or spare settings.

On a paired panel, add `--panel-box-service`, select the lane on page 114
and tap RFID within ten seconds. The 2.1.3 dispatcher routes widgets
71–74 to `HandleRfidEvent` (161139–161150), which uses the previously
selected lane (111823–111842). The selected lane and panel identity must
still match after the scan. This operation works without commissioning
a heated standalone service route. The bridge still needs manual controls.

#### Automatic stationary reads

Provision `--box-auto-tags` and the [measured reader map](README.md#box-and-panel-options).
Both switches default to off. The independent host stores separate
preferences under `/var/lib/plus4-box` for each commissioning digest.
An absent or malformed preference leaves that switch off. A failed
write disables that switch in memory. Check storage before restarting
because the previous on-disk setting may still be present.

Use `--control --manual` with the bridge. The [QIDIStudio commands](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L127-L130)
accept `ENABLE="1"` or `ENABLE="0"` through `printer.gcode.script`.

| Command | Confirmed controller field | Trigger when enabled |
| --- | --- | --- |
| `SET_ENABLE_RFID_READ` | `auto_read_rfid` | One observed insertion edge on an otherwise unchanged Box |
| `SET_ENABLE_INIT_READ_RFID` | `auto_init_detect` | The first idle sample after the next commissioned Klippy startup |

Only enable reads with a cold idle printer, no selected job and a clear
disarmed path. Keep unrelated tags away. Use `--filament-catalog` to
resolve labels. The host checks every half second and requires two
stable seconds before dispatch. A busy printer, missed observations,
ambiguous reader, changed inputs, disabled switch or expired five-second
window discards pending work. A failed read does not trigger retries.
The same stationary reader and validation rules apply. A person moving
a tag without a switch transition can leave an old result in the display.
Inspect the spool and request a manual refresh if unsure.

With `--panel-box-service` the two reader switches also accept changes
on page 133. The 2.1.3 dispatcher maps widgets 4 and 5 to insertion
and boot reads (161987–162000). Its renderer assigns pictures 402/403
to `b3` and `b4` (105473–105560). A changed setting or paired panel
invalidates an old touch. Neither switch authorises spool movement.

The separately commissioned [automatic insertion](README.md#automatic-spool-insertion)
uses the same stationary reader before its first move. Check
`plus4_handover.colour.insert_slots` for enabled lanes. Page 114 shows
the operation on the selected lane even in read-only mode. The
client flow stop also works during the initial two-second wait.
The reader setting alone never enables this motion.

#### Import and label a spool

Pass `--filament-presets /path/to/filament-0.4.json` to expose a validated
local JSON snapshot under `/server/files/config/filament-0.4.json`.
The file can contain up to 256 entries and 256 KiB. Vendor, type,
unique five-character ID and temperature ranges are required. Supported
drying fields are retained for clients. The file stays outside the build.
The older INI catalogue is independent of this option.

In `--control` mode, use `printer.gcode.script` to assign a display label
to a present lane on a stationary, disarmed Box with clear path and inlet.
For example, with a matching local entry named `Example Sample PLA` use

```text
UPDATE_FILAMENT_INFORMATION SLOT=1 VENDOR=Example FILAMENT="Sample PLA" COLOR=123ABC
```

The equivalent `POST /printer/multi_color_controller/set_filament_info`
or `printer.multi_color_controller.set_filament_info` JSON-RPC request
takes these fields and returns `"ok"` on success.

```json
{"slot": 1, "vendor": "Example", "filament": "Sample PLA", "color": "#123ABC"}
```

Use a numeric slot or its decimal string. The colour can include a leading
`#`. Both forms use the same local preset lookup and sensor checks.
The bridge lists the setter only with control mode and installed presets.
It accepts writes by POST and JSON-RPC only. The stock endpoint's scalar
handling is [inconsistent](../../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md#material-update-request).
This interface implements the intended arguments. Live vendor client
interoperability has not been verified.

Box slot numbers are zero-based. Supply six hexadecimal digits and the exact
vendor and filament names. A vendor prefix on the filament name is optional.
The bridge handles this command locally. It never writes printer variables
or changes heater targets, drying, routing or spare selection. A label
expires when the lane count changes, the spool disappears, the Box goes
offline or the bridge restarts. An unobserved spool swap that leaves the
switch unchanged cannot be detected. Check the spool independently.

On an external-spool profile with presets, use `SLOT=16` for the
external label. The enabled inlet switch must detect filament. If a Box
is monitored, the shared path must also be clear. The controller's
`extra.identity` is `external` and `extra.filament_info` holds the
current label. No Box objects are invented for a printer without a
monitor. A passively connected Box can report `box_count=1` with
`enable_box=0`. The external label is independent of the operation slot
and never establishes a loaded Box lane. A sampled loss of supply,
a disabled sensor, an occupied or unavailable monitored path, or a
service restart clears the label. A change between samples can go unseen.
The command never writes saved variables or estimates remaining filament.

The command fields follow the 2.1.3 controller's
`cmd_UPDATE_FILAMENT_INFORMATION`, `ExternalAdapter.get_status` and
`_get_v2_filament_id`. The
`BaseAdapter._flatten_into` convention uses underscore separators
and preserves `color_rgb_str` as a list. See the
[controller index](../../analysis/firmware/2.1.3/controller-wrappers.csv).

#### Box page on the 2.1.3 panel

With `--panel-files` and one connected Box, open Controls and tap the
Box button. The view defaults to read-only. It normally hides empty lanes
and marks present spools
without a current label with `?`. It checks the label against fresh sensor
counters independently of the bridge. Tap Back to return to Controls.
A missing catalogue or lost Box ends the view. [Stationary tag reads](#read-a-stationary-spool)
require separate commissioning.

An external-spool profile shows its inlet beside the four lanes on page
114. With [`--no-box`](README.md#printing-without-a-box), the same Controls
button opens page 113 with just the inlet. A clear inlet reads `Empty`.
A detected spool shows its assigned type and colour, or `?` without a
current label. If the panel observes removal, loss of switch evidence or
an occupied Box path, it suppresses that assignment. Assign the spool again
through the bridge after replacement. Swaps between samples can go
undetected. The external field is read-only. It cannot load, heat or edit
the spool.

The read-only view also follows standalone service operations. During
insertion the lane cycles through `Wait`, `Insert` and `Park`. A latched
service fault marks the affected lane with `Check` on red even if the
spool has been removed. The field identifies the interrupted operation.
Check the lane switch separately for current presence. Neither a touch
nor a page change clears the fault.

For attended service, first commission the [standalone route](#standalone-box-controls)
and meet the same cold, idle and positioning requirements. Add
`--panel-box-service --control --manual` to the local bridge. This also
shares the file catalogue and enables authenticated manual client controls.
Panel print starts require their own switch.

1. Select a present lane and check the field reads `Sel 1` through `Sel 4`.
   These are the four lanes in order, corresponding to client slots 0 to 3.
2. Within ten seconds, press Load, Unload or Eject in a separate touch.
   **Load can cut and withdraw the currently loaded material before feeding
   the selected spool.** Unload requires the currently guarded lane.
   Eject requires an explicit `eject_mm` limit for this lane. **Eject
   also authorises a heated unload and cut if this lane is loaded.**
3. Stay with the printer. `Wait` and `Sent` indicate a pending request or
   acknowledgement. The active lane can show `Feed`, `Heat`, `Cut`, `Out`
   or `Purge`. During `Eject` the lane field disappears when the presence
   switch clears. Check for `idle` and an empty lane in `plus4_box box1`
   before removing the spool. If `Check` appears, inspect the local service
   status. Verify a load or unload using `box_extras.loaded_slot`. Returning to Controls
   does not cancel. Keep [flow stop](#stock-local-print-options) or
   `printctl.py abort-change --yes` available.

The display drops selection on a changed label, lane, path, encoder,
tool timestamp, paired identity, bridge route or ambiguous gesture.
The bridge rejects old requests. Klippy checks the selection against
the live sensors before accepting, then monitors panel connection and
identity throughout the operation. A lost acknowledgement is never retried.

In the 2.1.3 display decompilation, Control page 35 widget 13 opens
`SlotParamsSetConfirm` (lines 158648–158651). Lines 93440–93448 choose
page 114 with a Box or 113 without one. `ShowZeroBoxPage`
(93608–93679) and `RefreshSlot` (99046–99061, 103879–103929) use
`t1` for external slot 16. Lines 99046–99061 and 103907–104475
in `RefreshSlot` assign `t5`, `t6`, `t13` and `t14` to the four lanes
after the external spool. Widget 1 goes back to page 35 (160986–160990).
The page dispatcher (160991–161050) assigns selectors 11–14 to `p6`–`p9`.
`UpdateSlotOperationUI` (111602–111652) numbers them 1–4 on the first
Box. Widgets 3 and 4 call the load and unload handlers (111664–111716
and 111755–111777), which subtract one for the command slot. Widget 2
uses `HandleUninstallEvent` (111789–111812), which sends `E_BOX SLOT=`
with the same numbering. Widget 10 selects the external spool.
The independent renderer converts RGB to RGB565 and chooses contrasting
text locally. Physical appearance and touch timing still need bench checks.

#### Automatic reload on the 2.1.3 panel

From the Box page, open Settings. The automatic reload switch shows the
current [commissioned spare preference](#automatic-reload). It is hidden
without a spare plan. The two [RFID switches](#automatic-stationary-reads)
remain hidden unless automatic stationary reads were commissioned. Return to the lane list using the Box button or to Controls
using Back.

For attended changes, use `--control --panel-reload`. This shares the
file catalogue. Print starts and lane service have separate permissions.
Tap the switch once on a cold, idle printer with a clear path and no
selected file. The display follows the controller's confirmed setting.
An intervening client change invalidates the previous view. The bridge
sends one request, and Klippy checks the paired panel and the expected
old value before writing the same preference used by QIDIStudio.
If the switch does not change, check the printer and preference storage
before trying again. Enabling this option allows a future automatic feed
from a commissioned spare.

The display dispatcher maps page 114 widget 20 to page 133 (161070–161072)
and widget 6 there to `auto_reload_detect` (161964–161984). The handler
inverts the current value (111732–111745). The renderer (105569–105608)
uses `b5.picc` and `b5.picc2` with picture 403 for enabled and 402 for
disabled. Only the existing panel resources supply these images.

### Service and host maintenance

The API operations below require `--control`, the bridge API key and
the individual options shown. They start disabled. Keep the key private.
[Dashboard restarts](#restart-from-fluidd) have a separate permission.
The bridge checks for a cold, idle printer with no active remote
transfer. The [native checks](printing.py) include actual heater
readings, targets, motion, SD selection and pause state. A printer
restart or power request also checks the service instance, profile,
sample age and Box activity under the Klipper command lock.

| Option | POST route | JSON-RPC | Effect |
| --- | --- | --- | --- |
| `--client-restarts` with `--library` | `/server/restart` | `server.restart` | Reopen the bridge against the same Klippy instance. |
| Same | `/printer/restart` | `printer.restart` | Reload Klippy inside the supervised process and reopen the bridge. |
| Same | `/printer/firmware_restart` | `printer.firmware_restart` | Request Klipper's controller restart sequence. This does not install firmware. |
| `--user-service webcam` | `/machine/services/start`, `stop` or `restart` | `machine.services.start`, `.stop`, `.restart` | Pass `{"service":"webcam"}` for the configured auxiliary user unit. |
| `--host-power` | `/machine/reboot`, `/machine/shutdown` | `machine.reboot`, `machine.shutdown` | Ask the host to reboot or power off. Requires pre-existing non-interactive permissions. |

Restarts and host power take no parameters. The service restart names
`klipper` and `moonraker` use the first two restart paths with their
usual permissions. The bridge cannot start or stop the core units.
Repeat `--user-service` for up to eight auxiliary systemd user services
without the `.service` suffix. Choose only independent services safe
for an operator to switch. The bridge reports their states through
`machine.system_info`.

After restart acceptance, reconnect using the original API key.
Named sessions, one-use tickets and the temporary Basic login expire.
The bridge waits up to 30 seconds for an idle instance with the matching
profile, previous instance identifier and Klippy startup reason. An
unexpected instance requires local inspection. Restarting the resident
systemd unit directly would trigger the service recovery path.

Host power has **no interactive confirmation**. Leave it disabled
until clean shutdown, independent recovery and local access have been
tested on the target machine. The bridge queries
[login1](https://manpages.debian.org/bookworm/systemd/org.freedesktop.login1.5.en.html)
before reserving the printer, then requests power through
[systemctl](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)
without prompting. A successful response indicates submission.
The printer remains locked through supervisor shutdown. Failure to
launch the tool can release a reservation before the supervisor takes
ownership. An uncertain command result leaves the printer locked.
Check the actual host and supervisor state locally before recovery.

The [replay](rehearsal.py) uses packaged Klippy with simulated devices.
[Bridge tests](../tests/test_slicer.py) replace host commands with
test doubles. Physical MCU reconnect timing, systemd authorisation and
clean power cycles require separate bench validation.

### Local update manager

The [update manager](updates.py) follows the
[Moonraker update interface](https://github.com/Arksine/moonraker/blob/master/moonraker/components/update_manager/update_manager.py).
It delegates installation to independently provisioned systemd user
units. With no inventory, status returns an empty `version_info` and
updates stay disabled. No vendor installer, download credentials or
privileged service is included.

Use `--update-state /private/versions.json` to read a trusted inventory.
The file must be regular, at most 32 KiB, owned by root or the bridge
user on Linux and protected against group and other writes. Keep the
directory private and separate from uploads. For example, a site
providing a local web release and a host release might report

```json
{
  "fluidd": {"version":"1.0.0","remote_version":"1.1.0","rollback_version":"0.9.0"},
  "klipper": {"version":"2.0.0","remote_version":"2.0.0","rollback_version":null}
}
```

Provide one to twelve component records. Names start with a lowercase
letter and use lowercase ASCII letters, digits, underscores or hyphens
up to 48 characters. The bridge fixes the component list at startup.
`klipper`, `moonraker` and `system` identify the corresponding independent
host components. Other names identify client builds. The reserved names
`client`, `status`, `recover` and `full` cannot be component names.
Version labels must describe the installed, available and previous
releases respectively. Use null when no recovery release exists.

| Route under `/machine/update/` | JSON-RPC | Behaviour |
| --- | --- | --- |
| `GET status` | `machine.update.status` | Read the inventory and busy flag. Optional `refresh=true` also reads from disk. |
| `POST klipper`, `moonraker` or `system` | `machine.update.klipper`, `.moonraker`, `.system` | Update that component to its advertised version. |
| `POST client` | `machine.update.client` | Select a client with `{"name":"fluidd"}`. |
| `POST full` | `machine.update.full` | Install the advertised set together. |
| `POST recover` | `machine.update.recover` | Select a component by name to restore its previous release. Hard resets and dependency changes are disabled. |

API writes require the bridge API key and `--control`. The
[offline panel action](#offline-system-update-from-the-213-panel) has
separate permission. Provision
`plus4-update-NAME.service`, `plus4-update-full.service` and
`plus4-recover-NAME.service` only for operations you authorise. Replace
`NAME` with the corresponding inventory name. Each unit must be loaded,
inactive, `Type=oneshot` and `RemainAfterExit=no`. The installer must
validate its own source and integrity, install into a separate release
location, then atomically publish the actual installed versions before
exiting. Never modify the live controller tree in place, restart the
supervisor from the installer or overwrite the stock recovery path.
Activation of a new commissioned release still requires the
[handover procedure](README.md#commissioned-single-spool-printing).

The bridge holds the cold idle printer lock during the installer and
version check. It waits up to 180 seconds, compares every reported
version with the expected result and rejects unrelated changes. A
missing unit or a version already installed causes no installer start.
An uncertain process failure keeps the lock for local inspection.
Follow `notify_update_response` for the application, operation ID, message
and completion flag. A verified change also emits `notify_update_refreshed`.
The [offline tests](../tests/test_slicer.py) replace systemd and the
installer inventory with fixtures. They cannot verify a site's installer
or the bootability of any installed release.

### Case light and WLED

The optional [Moonraker device interfaces](https://moonraker.readthedocs.io/en/latest/external_api/devices/)
start with empty device and strip lists. Enable `--power-caselight` to
expose the printer's `caselight` output. Changes also need `--control`
and `--manual`, which grant the wider set of [manual controls](#manual-controls).
Only the existing case-light gesture is reachable through this power
interface. The bridge checks the resulting Klipper value before reporting
a change with `notify_power_changed`. It cannot switch the printer supply,
heaters, motors or other pins.

| HTTP under `/machine/` | JSON-RPC | Parameters |
| --- | --- | --- |
| `GET device_power/devices` | `machine.device_power.devices` | None |
| `GET device_power/device` | `machine.device_power.get_device` | `device=caselight` |
| `POST device_power/device` | `machine.device_power.post_device` | `device` and `action` of `on`, `off` or `toggle` |
| `GET device_power/status`, `POST device_power/on` or `off` | `machine.device_power.status`, `.on`, `.off` | Device names as keys, such as `{"caselight":null}` |
| `GET wled/strips` | `machine.wled.strips` | None |
| `GET wled/strip` | `machine.wled.get_strip` | `strip` |
| `POST wled/strip` | `machine.wled.post_strip` | `strip`, `action` and optional settings |
| `GET wled/status`, `POST wled/on`, `off` or `toggle` | `machine.wled.status`, `.on`, `.off`, `.toggle` | Strip names as keys |

For separate lighting, add up to four trusted origins with
`--wled-strip bench=https://lights.example.org` and optionally
`--wled-ca /private/lighting-ca.pem`. Use a trusted HTTPS proxy if
your strip supports only HTTP. The bridge uses the
[WLED JSON API](https://kno.wled.ge/interfaces/json-api/) at `/json`
and `/json/state`. It sends no printer credentials and follows no
redirects. Writes require `--control`. In addition to `on`, `off`
and `toggle`, the single-strip route accepts `control` to turn on
and adjust a strip. With `on` or `control`, use preset 1–250,
brightness 1–255 and segment zero speed and intensity 0–255.
The result reports the subsequent device reading. Check the latest
state before repeating an uncertain command, especially a toggle.

The [packaged manual replay](rehearsal.py) checks the case-light
output with synthetic controllers. The [WLED test](../tests/test_cloud.py)
uses a loopback TLS server. Neither verifies a physical lamp or strip.

### Local accounts

Enable `--accounts --control` only on a trusted loopback bridge with
an SSH tunnel. Install `PyJWT>=2.15.1,<3` in the bridge environment
using Python 3.10 or newer. Only enable this option if every local
account should have **all enabled printer controls**, including
heating, motion and remote jobs. Client account administration requires
the temporary bridge API key. Keep it out of scripts, URLs and shared
files. The physical panel has a [separate permission](#panel-local-accounts).
A dashboard Basic login or camera ticket cannot administer accounts.

| JSON-RPC | HTTP | Required identity and fields |
| --- | --- | --- |
| `access.users.list` | `GET /access/users/list` | Bridge key. Lists usernames, source and creation time. |
| `access.post_user` | `POST /access/user` | Bridge key. Supply `username` and `password`. Returns a new user session. |
| `access.get_user` | `GET /access/user` | Current account. Clients without a named account get null fields. |
| `access.user.password` | `POST /access/user/password` | User session. Supply `password` and `new_password`. |
| `access.user.password_by_name` | `POST /access/user/password_by_name` | Bridge key. Supply `username` and `new_password`. |
| `access.delete_user` | `DELETE /access/user` | Bridge key. Supply `username`. |

Use JSON request bodies for passwords. Usernames use up to 64 ASCII
letters, digits, dots, hyphens or underscores. Choose a unique password
of 15–256 characters. The bridge supports 32 accounts, 64 sessions
and up to ten failed password checks per minute across the bridge.
The private library stores a salt and a PBKDF2-HMAC-SHA256 verifier
with 600,000 iterations per password. See the
[OWASP password storage guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html).
Protect library backups like the original. Without a persistent library
the accounts disappear on restart.

Read `GET /access/info`, then send `username` and `password` to
`POST /access/login`. The only supported source is `moonraker`.
Use the returned `token` in an HTTP `Authorization: Bearer` header or
the WebSocket identification field `access_token`. Access lasts one
hour. Send `refresh_token` to `POST /access/refresh_jwt` within seven
days to replace the access token. Reconnect with the replacement.
The server verifies tokens with [PyJWT](https://pyjwt.readthedocs.io/en/stable/api.html)
and checks active session membership. A restart ends all sessions.

Send an empty JSON object to `POST /access/logout` with the user token
to sign that user out everywhere. Deletion and password changes also
revoke sessions, including open WebSockets, one-use tickets and live
camera feeds. Signing out does not stop a print or undo accepted actions.
The [account tests](../tests/test_accounts.py) use disposable identities
and synthetic camera frames. The [stock log exporter](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md)
queries the user list. No QIDI account or cloud binding is provisioned
by this interface.

### Panel local accounts

**Anyone with physical access to the display can create, reset or
delete local users while this option is enabled.** Leave it off on a
shared printer. Panel text travels in clear over the serial cable and
then through the private local socket. Use disposable credentials on
a trusted bench. Disable serial capture. The independent driver masks
passwords in display writes, but the panel's built-in keyboard may show
them during entry.

Enable `--panel-accounts --accounts --control --panel-network` with
`--network-interface eth0` or `--network-interface wlan0` and a persistent
private `--library`. Follow the [local account prerequisites](#local-accounts).
This manages the same users as the bridge API. It has no effect on
QIDI Link registration or the host's Linux accounts.

1. From idle Home, open Network. Choose **Local** or tap the Network
   tab again, then choose the user list on page 88. With Link pairing
   configured, the account button keeps its Link function. Use the
   Network tab for local users.
2. Page 89 shows six names at a time. Use the arrows for more. Check
   the entire username before selecting a row. If the panel truncates
   similar names, use the API instead.
3. Add a user on page 90 or choose a row to reset its password on page
   91. The keypad accepts up to 63 printable ASCII characters per field.
   Passwords need at least 15 characters. Type the replacement twice
   when resetting. Forms expire after two minutes.
4. Use the row's delete control to open page 93. Confirm within 30
   seconds or cancel. Resetting or deleting a user revokes their
   existing sessions. Creating a user leaves them signed out.
5. A concurrent change invalidates the selection. If the display shows
   `Check users`, review the current list and verify the result before
   retrying. The bridge never retries a lost acknowledgement.

The 2.1.3 xindi export identifies the list and forms at lines
53995–54451, click handlers at 160004–160441 and keyboard fields at
162728–162765. The connection from page 62 to 88 is an independent
navigation choice. Verify that the installed artwork emits these
events before relying on the controls.

### Local dashboard

The optional server reads a trusted web build from a local ZIP with
`index.html` and `config.json` at its root. No client files are shipped.
All scripts in that build can act with the bridge's permissions. Inspect
the source and any configured endpoints before use. Use a fresh browser
profile, the WebSocket environment and the SSH tunnel described above.

```sh
"$HOME/plus4-bridge/bin/python" -I -B /usr/local/lib/plus4-handover/slicer.py \
  --dashboard "$HOME/trusted-fluidd.zip"
```

Open `http://127.0.0.1:10088/` and sign in with HTTP Basic user `plus4`.
Read the temporary `dashboard-password` file named at startup. It changes
on restart and is separate from the slicer API key. Browser writes and
WebSocket upgrades require a matching loopback origin. The bridge refuses
service workers, so an offline app registration warning is expected.
Read-only sessions reject preference writes as well as job commands.
Add `--control` only for an attended, commissioned bench.

* `machine.system_info` and `machine.proc_stats` expose selected platform
  and resource data. Live sessions requesting statistics also receive
  `notify_proc_stat_update`. Process statistics describe the bridge.
  An authenticated `desktop` session identifying itself as `QIDIStudio`
  receives these updates automatically. Other clients can request
  `machine.proc_stats` on the socket to start updates.
* `configfile` and `/server/files/config/plus4-view.cfg` show selected
  dimensions, limits and tuning values. Empty section markers identify SD,
  pause and display support and the cancel macro. This read-only view
  excludes the live configuration paths, pins and executable macro bodies.
* `printer.gcode.help` lists supported console commands. `M105`, `M114`,
  `STATUS` and `HELP` use bridge snapshots. `server.gcode_store` keeps up
  to 1,000 recent bridge entries in memory, with live responses via
  `notify_gcode_response`. The console cannot run arbitrary scripts.

### Restart from Fluidd

On an attended bench, add `--dashboard-restarts` to `--dashboard`,
`--control` and a persistent `--library`. Only use a trusted dashboard.
Any script in that build with the temporary dashboard login can request
a restart. The stock client asks for confirmation. There is no additional
confirmation at the bridge.

Open the top-right menu and expand **Services**. Restart **klipper**
to reload Klippy or **moonraker** to reopen the bridge. These entries
represent the running processes. They do not control systemd units.
The stock client also shows a Klipper Stop button. The bridge refuses
that action. To reconnect after a restart, read the new temporary
password file and sign in again.

This option permits the three [restart operations](#service-and-host-maintenance)
over the dashboard's authenticated same-origin WebSocket, including
`printer.firmware_restart` for a controller restart. All three require a
cold idle service. Host power, updates and auxiliary services retain
their separate API key requirements. A client name, one-use ticket or
named account alone has no dashboard restart permission.

### Live endstops

On **Tune → Endstops**, use the refresh button for a new sample. The
authenticated `GET /printer/query_endstops/status` and JSON-RPC
`printer.query_endstops.status` take no arguments. The console commands
`M119` and `QUERY_ENDSTOPS` use the same read-only path. No motion or
heater permission is required.

The bridge calls [Klippy's endstop webhook](https://github.com/Klipper3d/klipper/blob/214fdb2877ff4640e9316a663c1b8b2e232c86fd/klippy/extras/query_endstops.py)
and checks for `open` or `TRIGGERED` on `stepper_x`, `stepper_y` and
`stepper_z`. The Plus4 uses virtual endstops. These readings cannot
establish a homed position or confirm probe calibration. A busy query,
a service change or a missing reading returns an error. The bridge
does not return a cached reading on failure.

### Levelling from Fluidd

Add `--control --dashboard-levelling` to the bridge to let authenticated
clients use the stock **Tools** menu and **Tune → Bed Mesh Controls**.
The option grants these commands to API clients too. The separate
`--manual` and `--panel-adjust` options do not enable them.

**Tram and Calibrate can move the toolhead and both Z drives immediately.**
Follow the [cold preparation checks](README.md#attended-cold-preparation)
first. Use only the commissioned stock probe on a clear, attended bench.
All heater targets must be zero and readings strictly between 0 and 45 °C.
Disarm the Box. Release any selected file. Home all axes before calibration,
tramming or profile changes. Use the local operator controls or the
[manual option](#manual-controls) for homing.

**Check the bridge settings before choosing Calibrate.** With
[heated levelling](#heated-levelling) enabled, Calibrate and the plain
`BED_MESH_CALIBRATE` API command also heat the bed. The Fluidd button
does not ask for a temperature or a second confirmation.

| Control | Effect |
| --- | --- |
| **Tools → Z_TILT_ADJUST** | Clear the active surface, adjust both Z drives and home Z again. No mesh remains active. |
| **Calibrate** | Clear the active surface. If tramming is missing or was interrupted, tram and home Z first. Check 9×9 measurements and a 25×25 interpolated surface. |
| **Clear Profile** | `BED_MESH_CLEAR` turns off mesh compensation. Saved profiles remain listed. |
| **Save As** | Save the current verified mesh under a local name. The optional removal of `default` follows the save on the same WebSocket. After a failed save the socket blocks removal until a successful save or reconnection. |
| **Load Profile** | Load a verified profile from this Klippy session and tramming cycle. The bridge checks the measured points and the resulting surface. |
| **Delete Profile** | Remove a session entry. Clear the active surface separately. |

The same commands work through `printer.gcode.script`. Send one command per
request. The profile form is `BED_MESH_PROFILE SAVE="Plate A"`, with
`LOAD` and `REMOVE` using the same syntax. Use up to 40 ASCII letters,
digits, spaces, dots, underscores or hyphens. Start with a letter or digit
and avoid trailing dots and spaces. The bridge reserves `default` for
calibration and limits saves to 16 profiles including the default.
Klippy keeps the profiles in memory. Releasing motors, repeating Z tilt
or probing outside this preparation cycle invalidates earlier profiles
for loading even if they are still listed. The bridge does not run
`SAVE_CONFIG` or restart Klippy.

Use `printer.breakmacro` or the local `abort-prepare --yes` during probing.
The request takes effect at a probe sample or command boundary. Closing a
browser does not cancel motion. Verify the controller state locally before
retrying after any communication failure. A failed mesh or failed load
clears the active surface while Klippy is ready. These commands do not
start a job.

### Dashboard verification

In an offline Chromium session, the unmodified QIDI Tech Fluidd
`v1.30.4-0e2802f` from Plus4 2.1.3 opened the dashboard, uploaded a job
with **Upload & Print**, displayed progress and sent pause, resume,
cancel, both interrupts, clear file and confirmed emergency stop to a
synthetic printer. The **Re-Print** tab displayed the cancelled job and
started a fresh copy. The packaged Klippy replay below the HTTP layer
uses file output and no physical heat. With the separate restart
permission, the stock Services menu sent both restart requests to a
simulated bridge. Configuration editing remains unavailable.

### System log downloads

The stock Fluidd **System** page has two download buttons. Each produces
a filtered text log of up to 256 observed state changes since bridge
startup. The first line identifies the independent service. Times are UTC.

| Download | Recorded fields |
| --- | --- |
| `GET /server/files/klippy.log` | Klippy service state, print state and whether a Box feed or colour fault was observed |
| `GET /server/files/moonraker.log` | Klippy connectivity, MQTT status and print history storage state |

Both require normal bridge authentication or a fresh one-use download
ticket. Neither endpoint reads a host log or accepts a filesystem path.
No raw console messages, job names, credentials, addresses or fault IDs
are collected. Polling can miss short transitions. Repeated identical
samples add no lines. A restart discards both logs. Keep the downloaded
files private because they can reveal when a job ran.

### Print event notifications

On Linux add `--notifier-profile /private/print-events.json` to the bridge.
Use a private regular file owned by the service user, mode `0600`,
outside the checkout, runtime and job library. For example, to send
completion and error reports to a receiver you administer, use

```json
{
  "url": "jsons://notify.example.invalid/plus4",
  "events": ["complete", "error"]
}
```

The companion implements the [Apprise JSON](https://appriseit.com/services/json/)
HTTPS POST format with a fixed title `Plus4`, version `1.0`, type `info`
and the event name as the message. Use `jsons://` with a DNS hostname
or IPv4 address, optional port and simple path. The optional `ca` field
selects an absolute CA certificate file in place of the system trust
store. No URL credentials, query parameters, redirects, templates,
attachments, arbitrary messages or changes through the API are supported.
Only enable this for an endpoint allowed to see when you use the printer.

Select `started`, `paused`, `resumed`, `complete`, `cancelled` and
`error` individually or set `events` to `["*"]` for all six. A return
to printing after pause counts as a resume if the filename matches and
total duration has increased. The name, job ID and other print data
stay local. The first sample establishes a baseline. A separate worker
takes up to eight pending events and drops entries older than 30 seconds.
Delivery is best effort. Polls can miss short transitions. A full queue,
delivery failure or restart can lose events. There is no retry or replay.

Authenticated clients can query `GET /server/notifiers/list` or
`server.notifiers.list`. The list is empty by default. The optional
`plus4` entry shows selected events with the address redacted. It uses
its own receiver independently of the MQTT and cloud job options.

### Printer announcements

The local `plus4` feed reports a failed print, stopped Box operation, interrupted
preparation, a failed panel session, loss of a configured Box climate
sensor or heater probe, a print history storage fault or an interrupted
last job. Box and preparation messages share the [panel's step and lane
labels](README.md#panel-fault-messages). Inspect the machine locally.
A display failure alone does not stop an active print.
An interruption notice alone cannot establish that a recovery checkpoint
exists or that continuation is possible. No job names, private service
tickets or raw device errors are included.

An authenticated `desktop` socket identifying as `QIDIStudio` also receives
`notify_agent_event` with `agent` set to `plus4` and `event` set to `error`.
The [desktop reader](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1412-L1469)
uses `data.event` and [the fields in `data.results`](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.hpp#L89-L96).
The bridge sends `update` for each active condition and `remove` for
each inactive one at connection, then sends only changes. This clears
old notices on reconnect. Dismissing a Fluidd notice leaves the desktop
alert active until the condition clears.

The independent codes are `PLUS4-BOX`, `PLUS4-CLIMATE`, `PLUS4-STORAGE`,
`PLUS4-INTERRUPTED`, `PLUS4-PRINT`, `PLUS4-PREPARATION` and `PLUS4-PANEL`.
If a Box or preparation fault is active it takes the place of the generic print error.
Each message uses type and weight 1, no popup
and a local description in `prossess_message`. These local messages
stay off MQTT. Tests exercise the event format and state changes.
The [desktop snapshot handler](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1397-L1410)
clears existing rows before applying a `GetAll` result. The request
format, stock agent's full error catalogue and released desktop
rendering remain unverified.

Use the Fluidd notification bell or `GET /server/announcements/list`.
`include_dismissed=false` hides dismissed rows. The bridge observes the
native status during its regular sample. An incident disappears when its
condition clears. A replacement fault receives a new ID.

| JSON-RPC | HTTP | Behaviour |
| --- | --- | --- |
| `server.announcements.feeds` | `GET /server/announcements/feeds` | List the built-in and subscribed feeds. |
| `server.announcements.post_feed` | `POST /server/announcements/feed` | Add one named feed or return `skipped` for an existing subscription. |
| `server.announcements.delete_feed` | `DELETE /server/announcements/feed` | Remove a subscription and its cached entries. The built-in feed stays active. |
| `server.announcements.list` | `GET /server/announcements/list` | Return the latest incidents first. |
| `server.announcements.update` | `POST /server/announcements/update` | Refresh all feeds or a `subscriptions` list. Requires `--control`. |
| `server.announcements.dismiss` | `POST /server/announcements/dismiss` | Supply `entry_id` and optionally `wake_time` in positive whole seconds. Requires `--control`. |

Authorised WebSocket clients receive `notify_announcement_update`,
`notify_announcement_dismissed` and `notify_announcement_wake`.
Dismissal applies to all clients of this bridge until a reminder, a
new incident or a bridge restart. It cannot clear a printer fault,
release a recovery checkpoint or resume motion.

Optional RSS subscriptions follow the
[Moonraker feed interface](https://github.com/Arksine/moonraker/blob/master/moonraker/components/announcements.py).
Set `--control --announcement-origin https://notices.example.org`
and optionally `--announcement-ca /private/ca.pem`. Add or remove
`{"name":"updates"}`. The bridge fetches `/assets/updates.xml` on add
and explicit refresh. It follows no redirects and sends no printer key.
Choose a trusted public origin. Each authenticated control client can
request up to four feeds with names made of letters, digits, hyphens
and underscores. Names are lowercased. Use UTF-8 RSS with plain text,
an RFC 2822 publication date, an optional HTTPS link and unique GUIDs
starting with the feed name and a slash. Each feed is limited to 64 KiB,
32 entries and 12,000 characters of serialised entry data.

With a persistent library, subscriptions and the last successful
snapshot survive a restart for the same origin. Dismissals expire on
restart. Invalid refreshes leave cached entries intact. Remote entries
never generate printer fault codes or replace the local `plus4` feed.
[HTTPS tests](../tests/test_cloud.py) use a disposable loopback source.

### Local device listings

In stock Fluidd, open **System → System Information → Devices** and
refresh the selected tab. On the Linux bridge, enable only the groups
that authenticated clients may inspect. Repeat `--peripheral` for each
group. All three default to off. These read-only requests work without
`--control` and can reveal hardware identifiers, including serial numbers
in persistent paths. They describe the bridge host.

| Option | HTTP GET | JSON-RPC | Fields |
| --- | --- | --- | --- |
| `--peripheral serial` | `/machine/peripherals/serial` | `machine.peripherals.serial` | `serial_devices` lists port names, driver, type, stable paths when available and USB location. No serial port is opened. |
| `--peripheral usb` | `/machine/peripherals/usb` | `machine.peripherals.usb` | `usb_devices` reports bus, address, vendor and product IDs, manufacturer, product and serial. An optional system `usb.ids` file supplies descriptions. |
| `--peripheral video` | `/machine/peripherals/video` | `machine.peripherals.video` | `v4l2_devices` lists capture nodes, drivers, formats and discrete resolutions. `libcamera_devices` lists models and raw modes when the system Python bindings are available. |

Refresh reads Linux sysfs and the current device links. A device that
disappears or cannot be read may be omitted. Disabled groups return HTTP
403. The client cannot supply a path. Video refresh briefly opens readable
capture nodes for [capability](https://docs.kernel.org/userspace-api/media/v4l/vidioc-querycap.html),
[format](https://docs.kernel.org/userspace-api/media/v4l/vidioc-enum-fmt.html)
and [frame size](https://docs.kernel.org/userspace-api/media/v4l/vidioc-enum-framesizes.html)
queries. It checks up to 64 formats and 64 sizes per format without
starting a stream. Camera streaming needs [separate configuration](#live-camera).
The bridge does not query CAN devices.

### Network interface reporting

By default, both network maps are empty. Add `--network-interface eth0`
to the slicer bridge to share that interface with authenticated clients.
Repeat with `--network-interface wlan0` to include a second interface.
Use the actual Linux names on the bridge host. Only enable this where
those clients may see MAC addresses, IP addresses and traffic volumes.

* `GET /machine/system_info` and `machine.system_info` report active
  Ethernet and Wi-Fi interfaces with their IPv4 and IPv6 addresses and
  link-local flags. The bridge reads `ip -json -det address` on demand
  and caches the filtered result for ten seconds. Install `iproute2`
  for this view. A failed refresh clears the addresses.
* `GET /machine/proc_stats`, `machine.proc_stats` and the existing live
  statistics feed include receive and transmit bytes, packets, errors
  and drops from `/proc/net/dev`. `bandwidth` is the combined change
  in bytes per second. The first sample and counter resets report zero.

This read-only view works without `--control`. It does not select a
network, scan for access points, advertise a service or change routes.

### Manual controls

`--control --manual` enables attended dashboard controls on a commissioned
bench. This grants **every authenticated bridge client** the same access
through `printer.gcode.script` and `POST /printer/gcode/script`. The ZIP
is optional. Leave `--manual` off for ordinary upload and job control.
Keep the machine in sight. Closing the browser does not turn off heaters
or cancel a move. Check all targets and actual state before leaving.

The [command handler](manual.py) recognises complete gestures from the
2.1.3 dashboard and [QIDIStudio's local controls](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/PrinterTaskDispatcher.cpp#L114-L138). Klipper checks the service, job, sample age, pause and
accessory state under its command lock. It rejects unrelated commands,
extra lines, stale selections and repeated samples. A rejected or timed-out
request may need local inspection. Do not replay it automatically.

| Control | Accepted behaviour |
| --- | --- |
| Home | `G28` for all axes or an individual axis, with no SD selection, cooled heaters and stationary toolhead. The commissioned homing routine still applies. |
| Release motors | `M84` only, without arguments, on a cold stationary external-spool printer with no Box operation or thermal wait. Home again before jogging. |
| Jog | One absolute or relative X, Y or Z move after homing. Relative travel is limited to 100 mm. Position checks account for the current G-code origin. Moves stay at or above zero within the configured limits. XY speed is capped at 100 mm/s and Z at 10 mm/s. Chamber heating requires Z below 270 mm. |
| Extrude and retract | Relative E only on an idle external-spool profile. Both the target and the measured temperature must be in the configured extrusion range and Klipper must permit extrusion. Maximum 100 mm at up to 10 mm/s. |
| Temperatures | Set hotend, bed and installed chamber targets on calibrated PID heaters. Hotend and bed must stay below the configured maximum and below 370 °C and 125 °C respectively. Chamber requests use `M141` with a 65 °C limit and the homing and clearance checks. While printing, only verified external-spool jobs accept positive changes and hotend targets must stay in the extrusion range. Use `TURN_OFF_HEATERS` when idle. |
| Box | [Standalone loading, lane changes, unloading and ejection](#standalone-box-controls) require a commissioned standalone route. |
| Fans and light | Part, auxiliary and circulation fan settings use the printer's existing `M106` routing. Only the binary `caselight` output is addressable. |
| Speed and flow | During a verified running print, speed accepts 50–100% and flow accepts 90–100%, matching the paired panel. Pause, faults and active Box changes prevent tuning. |
| Skip a part | During a verified external-spool print, `EXCLUDE_OBJECT NAME=LID.STL_1` excludes one known part by name. Leave at least one other part active. The dashboard must supply the uppercase Klipper name using letters, digits, `_`, `.`, `+` or `-` within 128 characters. |

Use jobs with matching Klipper object definitions and start and end markers.
Check `exclude_object.objects` and `excluded_objects` before and after the
request. Duplicate definitions, repeated exclusions, tuning towers, heat
waits, Box jobs and reset requests are rejected. Klipper's native move
filter first observes five extrusion changes. Buffered motion can finish
and the selected part may receive more material before skipping begins.
Non-motion commands can still run. Cancel the whole job if needed.

QIDIStudio reads `fan_generic cooling_fan.speed` and writes
`SET_FAN_SPEED FAN=cooling_fan SPEED=0.70`. Both use the existing part
fan. The bridge also accepts Studio's three-line `G91`, `G1 E-10 F300`,
`G90` gesture with a signed integer distance. It rebuilds the move with
explicit relative extrusion under the same limits as dashboard `M83`.

Manual moves preserve the G-code modes and overrides, and bound nominal
travel to 30 seconds per request. Tuning may wait for the current SD line
to finish. The command must still belong to the same job and be less than
two seconds old when applied. Jogging and homing never queue behind an
active command. An emergency shutdown is separate from normal cancellation.

Offline Chromium checks used the stock controls for XYZ, home, extrude,
retract, three heater targets, three fan outputs, case light and speed
and flow overrides. The packaged replays separately exercise the controller
against synthetic endstops, temperature readings and SD traffic.
The two-part SD replay also checks that a move inside the excluded part
leaves the simulated toolhead in place and that the next part still moves.

### Manual controls on the 2.1.3 panel

Use `--control --panel-manual` on an attended commissioned printer with
the [paired panel](README.md#box-and-panel-options). This shares the local
file catalogue. Panel start and dashboard manual commands still need their
own options. Keep independent shutdown controls available. Watch actual
targets and movement before another press. A lost reply never triggers a
retry. Leaving the page or stopping the bridge does not stop a move or
turn off the heaters.

* Open **Controls** from Home. Home all axes cold, then choose **1**,
  **10**, **50** or **100 mm**. Check the highlight before jogging.
  The same distance applies to XYZ and filament until you leave Controls,
  lose the session or miss fresh samples. Each press requests one move.
  Retraction and extrusion use 5 mm/s on a hot external spool. The
  [dashboard travel and heater checks](#manual-controls) also apply here.
* Open the temperature keypad from Controls and finish the entry within
  30 seconds. Enter a hotend target from 1 to 369 °C, a bed target from 1 to 120 °C
  or an installed chamber heater target from 45 to 65 °C. The configured
  PID maximum must be higher. Enter zero to turn a heater off. A passive
  chamber probe cannot accept targets. Opening the keypad clears the
  selected move distance. Select it again before jogging. A motion,
  target, fan speed or job change during entry cancels the edit.
  Check the current reading before starting again.
* Press a heater button to switch it off. A second press on Controls can
  restore a temperature entered on this visit only after the bridge has
  acknowledged both requests and the observed targets agree. Typing zero
  clears the selection. Home can switch heaters off only. Check the target
  on Controls after each change.
* Open **Fans** from Controls. Each button switches its own fan between
  stopped and full speed. Use the sliders to set part, auxiliary and
  circulation fans to 0–100%. The panel shows whole percentages, so a
  rounded motor setting can display one percentage point lower. While
  dragging, the fan display holds its last reading for up to four seconds.
  If the speed changes elsewhere or the edit expires, check the refreshed
  values and start again. Use the fan icon to return to Controls.
* Wait at least two seconds between manual commands. A heater Off request can
  follow immediately. The bridge checks the paired instance and idle
  job again and Klipper checks the sampled motion clock under its lock.
* Release motors on Home or Controls only when cold and stationary with
  an external spool. Support the machine as needed and home again before
  jogging. Files and enabled Settings tabs also open from Controls.

The 2.1.3 `xindi` click handler opens the heater keypad on page 36
from page 35 button 3 (158583–158607). The keypad sends a page 35
setting and returns to Controls (162594–162659). After opening the keypad,
the bridge ignores late positive targets outside it. A session that
never opens the keypad still accepts direct Controls settings.
See also the separate [print keypad](README.md#print-keypad).
The same click handler maps page 35 buttons 6–9 to both move
and filament distance, 10–11 to home and release, and 14–21 to signed
axis and filament moves. Its separate numeric handler uses little-endian
values on widgets 0–2 and 22–24. Page 58 uses buttons 6–8 for the fans
and button 9 to suspend updates during a slider edit. Its sliders send
the page 35 settings for widgets 22–24. The companion rejects out-of-range
temperatures and does not supply a default preheat or move distance.
These mappings have been replayed offline. Actual panel input, motor
release under load and heater response still require attended qualification.

### Dashboard preferences

The [Fluidd version bundled with Plus4](../../docs/firmware/FIRMWARE-2.1.1-INSTALLED-FILES.md)
uses Moonraker's item API. The 2.1.3 package still calls the get, post and
delete methods with the `fluidd` namespace. The authenticated loopback
bridge stores this namespace in the independent job library.

| HTTP | JSON-RPC | Operation |
| --- | --- | --- |
| `GET /server/database/list` | `server.database.list` | List populated client namespaces and saved [preference backups](#preference-backups). |
| `GET /server/database/item` | `server.database.get_item` | Read a single key, or omit it to read the namespace. |
| `POST /server/database/item` | `server.database.post_item` | Store a JSON `value` at a required `key` in control mode. |
| `DELETE /server/database/item` | `server.database.delete_item` | Remove a key and return the previous value in control mode. |

Pass `namespace=fluidd` for every item operation. For nested settings use
a dotted key like `uiSettings.layout` or an array of keys in JSON-RPC to
keep literal dots. The combined settings limit is 64 KiB of encoded JSON.
Changes persist across sessions only with `--library`. All clients sharing
that library can read the settings. Keep credentials out of them.

Dashboard values have no authority over printer settings, broker binding
or camera sources. The vendor configuration database and its account
records are unavailable here. The packaged WebSocket replay exercises
these methods during a paused job.

### Preference backups

These 2.1.3 maintenance requests work in control mode with Klipper ready
and no active or paused print. Use the authenticated bridge. A backup
covers the Fluidd namespace and the supported [QIDI client settings](#qidi-client-preferences).
It excludes uploaded jobs, queues, history, credentials managed by the
service and machine configuration. Anyone with control access can restore
or replace these shared settings. Keep secrets out of client preferences.

| HTTP | JSON-RPC | Result |
| --- | --- | --- |
| `POST /server/database/backup` | `server.database.post_backup` | Save the current preferences. Returns `backup_path`. |
| `DELETE /server/database/backup` | `server.database.delete_backup` | Delete one named snapshot and return `backup_path`. |
| `POST /server/database/restore` | `server.database.restore` | Verify the checksum and restore both tables in one transaction. Returns `restored_tables` and `restored_namespaces`. |
| `POST /server/database/compact` | `server.database.compact` | Compact the local SQLite library. Returns `previous_size` and `new_size` in bytes. |

Pass `filename` when restoring or deleting. To create a snapshot, omit
`filename` for a timestamped `sqldb-backup-YYYYMMDD-HHMMSS.db` name
or supply a name beginning with a letter or digit. Use up to 96 ASCII
letters, digits, dots, underscores or hyphens. Reusing a name replaces
that snapshot. The bridge retains up to 16 names. Read `backups` in
`server.database.list` for the names to pass back.

`backup_path` is a logical identifier under `backup/database/`. The
snapshots live in the same SQLite library and survive restarts only
with `--library`. They cannot recover a lost library or import a vendor
database. Restore takes effect immediately. Refresh connected clients
to load the restored settings. Compaction accepts no arguments and
requires a library of at most 64 MiB with twice its size plus 16 MiB
free. It rewrites the library, including job storage, without restoring
any previous jobs.

### QIDI client preferences

The local bridge also implements the 2.1.3 `server.database.config`
methods over JSON-RPC and HTTP. The HTTP prefix is
`/server/database/config/`. Use POST even for reads, except that `delete`
uses DELETE. Control mode is required for writes and deletes. The
independent library keeps these records separately from Fluidd settings.
Use `--library` to keep them across sessions.

| Method suffix | Parameters and result |
| --- | --- |
| `select_all` | No parameters. Get all supported client preferences with defaults. |
| `select` | Pass `section`, `key` and optionally `default`. An unsaved preference returns the supplied default or a missing-item result. |
| `update` | Store `section`, `key` and `value`. |
| `update_batch` | Send an `items` array with up to 64 updates. An invalid item rejects the entire batch. |
| `delete` | Reset one key or omit `key` to reset the supported preferences in a section. |

For example, send `{"section":"general","key":"language","value":"fr_FR"}`
to `server.database.config.update`. The [supported keys and defaults](preferences.py)
cover display preferences under `general`, plus `printing`, `box` and `ai`.
Account, broker, P2P and network settings are excluded.

Live `notify_proc_stat_update` messages include those same supported
preferences under `config_items`. If the commissioned Klipper view
provides a positive nozzle diameter up to 2 mm, `nozzle.diameter` gives
its value as a decimal string. File metadata cannot override it.
Without a recorder, `timelapse.enabled` is false.
The [QIDIStudio receiver](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L1867-L1893)
reads `printing.polar_cooler`, the optional diameter and recording state
from these messages. A loopback WebSocket test checks a synthetic desktop
identity, preference updates and resets. The actual desktop identification
sequence still needs verification.

These fields store client choices. Saving one issues no printer command.
With [More and the chime](#more-settings-and-material-notices) enabled,
`general.sound` controls whether the next job finish can sound the beeper.
For example, a default `box.auto_read_rfid` value of `"1"` does not start a
reader. Check `multi_color_controller.auto_read_rfid` for the actual
[commissioned reader state](#automatic-stationary-reads). The same distinction
applies to spare selection, lights and video. Storing an AI preference
does not provide image analysis.

### Heater and fan graphs

Request [cached temperatures](https://moonraker.readthedocs.io/en/latest/external_api/server/#request-cached-temperature-data)
with `GET /server/temperature_store` or `server.temperature_store` over
JSON-RPC. The authenticated bridge polls roughly once per second and
retains up to 1,200 samples per sensor in memory, oldest first. The
response includes reported targets, heater power and temperature fan
speed alongside temperatures. Set `include_monitors=true` for optional
temperature monitors, whose readings can be null. Only known Plus4
printer and Box sensors reported by Klipper are eligible.

History starts with the bridge and clears after a sampling gap. Graphs
can lag during storage or camera work. Use live object queries for the
current readings. The same sensor names work in status subscriptions.

### Moonraker sensor queries

The authenticated read-only sensor routes share the temperature sample
window. These readings come from commissioned Klipper objects. They
require no external MQTT sensor feeds.

| GET | JSON-RPC | Result |
| --- | --- | --- |
| `/server/sensors/list` | `server.sensors.list` | `sensors` keyed by the available sensor IDs. |
| `/server/sensors/info` | `server.sensors.info` | Current descriptor for the required `sensor` ID. |
| `/server/sensors/measurements` | `server.sensors.measurements` | Numeric arrays by sensor and parameter, oldest first. Omit `sensor` to request all. |

Use `extended=true` on list or info for parameter names and units. The
sensor type is `klipper`. Temperatures and targets are in °C. Power and
fan speed are ratios. `history_fields` is empty because the bridge
doesn't attach sensor aggregates to a completed job.

When a commissioned Box reports valid climate data, `box1_climate`
includes temperature and percent humidity. Offline Boxes and the
driver's paired zero reading remove this entry. An unavailable monitor
breaks the measurement series for all of its parameters. Graph queries
through `server.temperature_store` retain the original null samples.

Calling `server.sensors.list` over an authenticated WebSocket also
enables `notify_sensor_update` on that connection. The first argument
maps changed sensor IDs to their current values. Unchanged samples are
silent. When a reading disappears, the bridge sends null once for the
lost fields. A restored sensor sends fresh values even if they match its
last reading. Three seconds without a new Klippy sample clears the
bridge's cached sensor values and graphs.

### Live camera

Camera access is disabled by default. The optional `--camera` argument
accepts one of two local sources. Choose one that is already available to
the unprivileged bridge account.

- `--camera mjpeg` reads JPEG snapshots from `127.0.0.1:8080/?action=snapshot`.
  The [firmware lineage](../../analysis/firmware/lineage/patches/v1_8_2-moonraker-untracked-readable.patch)
  records this mjpg-streamer convention. Any compatible local source can
  supply the endpoint. The bridge follows no redirects.
- `--camera /dev/video0` reads MJPEG directly from a free V4L2 device
  using system FFmpeg. Choose the actual device number on the bench.
  The bridge does not stop another camera owner or change permissions.

[Moonraker webcam discovery](https://moonraker.readthedocs.io/en/latest/external_api/webcams/)
is available through `GET /server/webcams/list`, `GET /server/webcams/item`
and `POST /server/webcams/test` and the equivalent JSON-RPC methods.
Select by `uid` or `name=Plus4`. Source changes require a local restart.
Discovery advertises a nominal 16:9 view. The original image dimensions
are preserved. A test checks for a fresh JPEG envelope, without decoding
the pixels or certifying the physical camera.

Use `GET /webcam/?action=snapshot` for a JPEG or `?action=stream` for
multipart MJPEG. The bridge accepts Fluidd's numeric `cacheBust`
timestamp on either request and discards it locally. Up to two requests
can share the reader. It releases the
source after three idle seconds during normal frame delivery. A stalled
source times out. The bridge serves no cached image older than half a
second. An independent camera server may have its own buffering and access
rules. Enabling the bridge does not secure that separate service.

For a client unable to set headers, request a single-use
[access ticket](https://moonraker.readthedocs.io/en/latest/external_api/authorization/)
with `GET /access/oneshot_token` or `access.oneshot_token` on an authenticated
session. Append `token` as a query parameter to **one** camera, recording, job download
or WebSocket request within five seconds. A WebSocket ticket grants the
same permissions as the issuing bridge. Keep URLs private and issue a new
ticket on reconnect. Never put the API key in a URL.

### Saved camera views

In control mode with a camera configured, clients can create up to eight
named views of the operator-selected feed. For example, send this JSON
to `POST /server/webcams/item` or `server.webcams.post_item`.

```json
{"name":"Bed","stream_url":"/webcam/?action=stream","rotation":180,"flip_horizontal":true}
```

The response contains `webcam` with its assigned `uid`. Supply that ID
with changed fields to update or rename a view. A POST using an existing
name updates that view. Use `DELETE /server/webcams/item` or
`server.webcams.delete_item` with `uid` or `name` to remove it.
Connected clients receive `notify_webcams_changed` with the updated list.
The configured `Plus4` entry remains read-only.

Clients apply rotation (0, 90, 180 or 270 degrees), mirroring, visibility,
aspect ratio and frame rate preferences. The feed and recording settings
are unchanged. The only allowed service is `mjpegstreamer` with the local
stream and snapshot paths above. Views cannot point to external URLs,
select devices or enable capture. With `--library`, views persist across
sessions and remain hidden while the camera is disabled. They are stored
separately from the two tables covered by preference backups.

### Retaining jobs across sessions

For a persistent library, provide an absolute path to a dedicated local
directory owned by the service account with mode `0700`. Start with an
empty directory outside the runtime and firmware trees. For example, if
the account has a private persistent home, run these commands once for
setup and read-only access.

```sh
mkdir -m 700 "$HOME/plus4-jobs"
python3 -I -B /usr/local/lib/plus4-handover/slicer.py --library "$HOME/plus4-jobs"
```

Use the same `--library` path each session. Prepared jobs, metadata, history and
the queue persist. Restarting always issues a fresh API key and never
initiates printing. Starting a saved job checks the commissioned profile
digest, native or Studio import setting, print mode and stored byte digest.
Reimport after a profile change. Recheck the actual filament, tooling,
calibration and clearances before starting an old job. The library is
private trusted storage. Anyone able to edit its database could replace
a job and its digest together.

The routes follow the [Moonraker file API](https://moonraker.readthedocs.io/en/latest/external_api/file_manager/)
for a single virtual `gcodes` root. Percent-encode names in URLs. Job
downloads, uploads, starts and deletion share a lock and can return HTTP
409 during another file operation. Cancellation bypasses this lock.
With `--control`, use `server.files.post_directory`, `server.files.delete_directory`,
`server.files.move` and `server.files.copy` over RPC or their HTTP equivalents.
For example, POST `{"source":"gcodes/cube.gcode","dest":"gcodes/tests/part.gcode"}`
to `/server/files/move`. An existing destination folder receives the source
under its current basename. The bridge refuses overwrites, recursive deletes,
moves into a source subtree and changes of upload format. A queued or
currently printing job can be copied. Remove it from the queue and wait
for printing to finish before moving it or a containing folder.

One SQLite transaction covers all jobs, explicitly created folders and
preview paths in a transfer. Copies have independent identities and retain the
original profile and byte checks. An explicit folder persists when empty.
Other folders are inferred from child paths. Each library holds up to 256
explicit folders and 256 local jobs. Mounted media uses a separate cache.

Before conversion, the scanner reads the first and last 2 MiB of the
selected G-code, or all of a smaller file. It ignores incomplete lines at
the gap. This includes footer estimates, material comments, diameter and
layer details and up to four PNG or JPEG previews. The first recognised
total filament weight or usage in grams can contain up to 16 comma-separated
values. The scanner sums these once, even when the slicer writes both
a header and a footer total. Supported block names are
`thumbnail`, `thumbnail_PNG` and `thumbnail_JPG`. Each image is limited to
1024 by 1024 pixels and 512 KiB of base64. The scanner checks the header
and dimensions without decoding pixels. For local and USB 3MFs it gives
priority to a single matching `Metadata/plate_N.png` or `Metadata/plate_N.jpg`
of at most 384 KiB. Ambiguous or missing artwork leaves embedded previews
available. Reimport an old entry to index additional previews.

### Browse on the 2.1.3 panel

With a commissioned 2.1.3 display, add `--panel-files` to share job and
folder names from this bridge. This is optional even when `--library` is
enabled. It works in read-only mode. The bridge periodically writes an
owner-only `panel-library.json` in the private runtime directory.
It contains names, upload identifiers, time estimates, a service instance
identifier, a monotonic timestamp and optional panel control state.
Treat the file as private even after the bridge stops. The display ignores
it after eight seconds or a service change.

With the printer idle, press Files on the main page. Page 4 shows up to
six entries. Select a folder, use the parent and previous/next controls,
or return to the local root or the main page. Folder names precede
filenames. Rows clear when a list shrinks. The browser replaces characters
outside a small ASCII set and limits labels to 40 characters. Similar
names can look alike. A changed list must be displayed again before a
row press is accepted.

When a local or USB file contains several [prepared plates](#saved-3mf-plates),
selecting the file opens a numbered list on page 4. This independent
browser uses the existing six rows and arrows. Plate numbers follow the
archive and may have gaps. Parent returns to the file list. Select a
plate to open page 5. A file with only one prepared plate opens directly.

Page 5 shows the logical path and, for recognised slicer comments, the
estimated print time. For a multi-plate file, check the plate number
(e.g. `P12`) beside the time before continuing. Back returns to the same
list page. The preview, Box assignments and levelling start all follow
the chosen plate. A changed upload requires a new selection.

The recording indicator follows the bridge's recorder. Use the USB tab
for [mounted jobs](#mounted-usb-jobs) and Local to return. Add
[image previews](#panel-thumbnails) to see the selected model.

For an attended, commissioned printer only, `--control --panel-start`
enables the Print button and includes `--panel-files`. Using `--control`
with `--panel-files` alone leaves the panel browser read-only. Review the
entire job, prepare the machine as described below and verify that the
bed is clear before pressing Print. Only enable this on a printer whose
panel and service account are accessible exclusively to trusted operators.

- Select the job, check its full path, then press Print within 60 seconds.
  Truncated or sanitised paths stay read-only. Replacing the upload, moving
  it or restarting the bridge invalidates the selection. For automatic Box
  jobs with `--job-mapping`, review [the lane assignments](#assign-lanes-on-the-213-panel)
  before starting. Pressing the Box toggle or
  a disabled levelling button requires going back and reselecting the job.
  To prepare a new mesh, see [Panel levelling](#panel-levelling).
- The panel thread sends one request on a private Unix datagram socket.
  The bridge checks the panel identity, idle state and two-second sample
  limit on receipt and after staging. This can reject large jobs on slow
  media. Normal profile, job digest, Box, mesh and Klippy checks apply.
  The display follows a checked job to the print page, including a job
  that pauses immediately for runout.
- `Requested` means the request was sent. `Starting` means the bridge
  accepted it. Neither guarantees motion. For `Check status`, `Check setup`
  or a missing transition, inspect the printer and job status before
  reselecting. A request is never resent automatically.
- With the recorder configured, the recording button switches the persistent
  `enabled` setting for the bridge. Check its new state before pressing Print.
  The switch does not start or stop a print.

This mapping comes from the 2.1.3 `xindi` host export. See `go_to_file_list`
and `refresh_page_files_list` for the page and row properties and the
page 4 branch at `decompiled.c` lines 157414–157579 for navigation.
`get_sub_dir_files_list` selects page 5. `refresh_page_preview` sets the name,
estimated time and recording indicator. Lines 162268–162527 distinguish
Back, Print, bed levelling, recording and Box selection.
[Transcript tests](../tests/test_panel_files.py) and the packaged cancellation
replay verify the host frames. The physical panel layout and UART timing
still need a bench check.

### Assign lanes on the 2.1.3 panel

Use `--panel-start --control --job-mapping` with an automatic Box profile.
Upload the job with these options enabled or rescan an older saved job
before selecting it. For a USB file, refresh the media with the option on.
Preview Print opens page 121. The separate Box toggle cannot override
the commissioned profile. Recording and optional levelling remain on Preview.

- When the file supplies valid `filament_type` and `filament_colour` lists
  for all used tools, the upper fields show the requested materials and
  colours. The bridge suggests distinct lanes of the same material with
  the smallest total RGB distance. If there is a tie or no complete match,
  assign the lanes manually. Only labels for the current insertion count
  participate. With incomplete file metadata the page shows tool numbers
  and the commissioned order where available. No suggestions affect a
  remote start, a queue entry or an unattended print.
- Check each displayed file tool against the physical spools. 1A through
  1D refer to slot0 through slot3 of the first Box. Only present, commissioned
  primary lanes are offered. A question mark for a spool label means the
  material is unknown. A question mark for an assignment needs a selection.
- Press a file tool and then a lane. Choosing a lane assigned to another
  tool swaps the two assignments. Only a complete assignment with no pending
  selection enables Start. Start returns to Preview and requests the
  [mapped print](#per-job-box-assignments) once. Back discards edits.
- Finish within the original 60 seconds. A changed upload, panel session,
  lane switch count, path switch count, motion count or material label
  invalidates the review. Reopen the file after any interruption. The
  bridge checks the panel and Box again after staging. An absent spool,
  stale status or incomplete file metadata can require a rescan or a new
  selection. No assignment changes the default for later prints.

The 2.1.3 `xindi` export associates the tool and lane fields in
`MultiColorSlots::MultiColorSlots` (lines 83805–84222 and 84410–84418)
and updates them in `ShowMultiColorPrintPage` (107330–109322).
The lower row uses material buttons `b6`–`b9`, lane names `t2`–`t5`
and colour swatches `j0`–`j3` (108507–109086). The page 121 handler at
161712–161831 supplies the touch IDs. `CalculateColorDistance` and
`InitializeSettingPage` (109371–110035) compare materials and RGB
distances. The independent host considers all valid permutations of up to
four lanes together and keeps the result local to this selection.
The packaged `panel-level-auto` replay uses a plate with reversed
numbering and verifies the suggestions and manual swaps before levelling,
automatic feeding and two changes. Physical visibility, touch timing and
spool routing remain unverified.

### Standalone levelling from Adjust

**Simulation only.** Use `--control --panel-adjust` for the paired 2.1.3
screen. This permission includes the local file list. It does not grant
print start, manual motion commands, heater controls or automatic feeding.
The separate [preview option](#panel-levelling) can start a job.

Follow the [attended cold preparation requirements](README.md#attended-cold-preparation)
including a clear bed and commissioned stock probe. Stay with the printer.
With the printer idle and heaters cold, open **Adjust** from Home, Controls
or Fans. Select **Auto level** and inspect the machine before pressing
Start within 30 seconds. **Start can immediately home, tram and probe.**
A changed position, panel, heater state or expired selection requires
a new review. The bed stays off by default. See
[heated levelling](#heated-levelling) before enabling a temperature.
Manual screw calibration and resonance controls remain outside this mode.

Back during review leaves without moving. During a running cycle the
back gesture on page 15 requests cancellation of that specific operation.
The request can race completion. An interrupted move can finish before
the next check. Monitor `plus4_handover.preparation` locally and keep
`printctl.py abort-prepare --yes` available. A lost panel, a missing
acknowledgement or a return to the menu never proves motion has stopped.
Check the result and mesh before using the machine. There is no automatic
retry. The finish page requires both the bridge acknowledgement and the
matching completed Klipper operation.

The 2.1.3 `xindi` export identifies Adjust as page 95 (47382–47389),
Auto level as page 14 (160460–160467), Start and Back as widgets 3
and 6 (157767–157785), motion as page 15 (41759–41769) and the return
from page 61 at 159362–159373. The `panel-adjust` packaged replay checks
cancellation during a synthetic probe, an empty mesh after interruption
and a new completed cycle with no selected file. The displayed stages
and physical button behaviour still need bench verification.

### Heated levelling

**Simulation only.** The optional `--levelling-bed TEMP` setting applies to
every enabled standalone calibration route. Use `--panel-adjust` for the
paired screen or `--dashboard-levelling` for Fluidd and its API. Both need
`--control`. Enable only the routes you intend to use. Keep the same cold
entry checks, attend the entire cycle and verify the bed PID calibration,
probe clearance and surface suitability first.

- Omit the setting or use zero to stay cold. A nonzero setting must be an
  integer from 35 to 120 °C and below the commissioned bed maximum.
- **Start** on page 14 uses the displayed target. For a lower target, tap
  the temperature and enter 35 °C through the displayed value on page 16.
  **Submitting the number starts calibration immediately.** The entry
  expires with the original 30-second review. Invalid entries cancel the
  review. Edits apply once and do not change the configured target.
- **Calibrate** in Fluidd uses the configured value. There is no override
  in the script. Separate tramming, profile changes, preview levelling
  and the local `prepare` command retain their cold behaviour.

After clearing the mesh, Klippy waits for the native bed PID controller
to settle before moving. Watch `plus4_handover.preparation.step` for
`bed-heating` and `heater_bed` for live readings. The nozzle fields on
page 15 still show nozzle data. A missing bed sample, changed target,
overshoot above 5 °C during warm-up or deviation over 2 °C after settling
interrupts the operation at the next check. The 30-minute preparation
limit includes heating. The other heaters must remain cold and off.

Use Back on page 15, `printer.breakmacro` or `abort-prepare --yes` to
interrupt. Check that the bed target has returned to zero after a stop,
failure or completion. **The surface can still be hot.** Verify the mesh
at the intended operating temperature. There is no automatic thermal
compensation or validation of a saved profile against the current bed
temperature. See Klipper's [probe calibration guidance](https://www.klipper3d.org/Probe_Calibrate.html).

The stock 2.1.3 `xindi` export shows the bed wait at 41739–41806,
the page 16 keypad at 157767–157788 and the page 14 widget 4 result at
162698–162718. The independent implementation rejects excess temperatures
and does not write vendor settings. The `panel-heated` packaged replay
cancels during warm-up and then measures a fresh mesh with a synthetic
thermistor and probe. Physical heat, UART timing and probe accuracy remain
unverified.

### Panel levelling

**Simulation only.** Add `--panel-levelling` to `--control --panel-start`
to enable the bed levelling button on page 5. Each newly selected job
starts with this option off. The button switches the indicator and the
`Level` label. It does not send a request or extend the selection timeout.
Pressing Print with `Level` selected requests cold preparation followed
by a print. Stay present. **Homing, probing, automatic feeding, heating
and printing can follow the Print gesture without another prompt.**

Use a cleared bed and the commissioned stock probe. The same requirements
apply as for [external spools](README.md#attended-preparation-and-start)
or [automatic Box preparation](README.md#attended-box-preparation-and-start),
including measured travel to the service station. Manual colour, guarded
single-lane and Beacon profiles cannot use this start path. A refused
request never falls back to an ordinary start. The option does not apply
to desktop, queue, broker or cloud jobs.

The bridge rechecks the upload and panel after staging. Klipper checks
the original gesture time and service identity, then the panel connection
and identity at preparation checkpoints until handoff. The preview reports
stages such as `Homing`, `Tramming` and `Probing`. Back leaves the preview
without cancelling. During preparation use `printctl.py abort-prepare --yes`
or the bridge's `POST /printer/print/cancel` endpoint. Wait for the
current operation to stop and check `plus4_handover.preparation`. A panel
fault after handoff does not automatically stop feeding or printing.

The 2.1.3 `xindi` export maps the two pairs of button images at lines
39001–39042 and the toggle at 162353–162360. The `panel-level` and
`panel-level-auto` packaged replays test a cancellation at a synthetic
probe trigger, a fresh selection and a complete print for each profile.

### Panel thumbnails

Use `--panel-thumbnails` on the slicer bridge to include `--panel-files`
and request images on Home and page 5. Install Pillow in the **bridge** Python
environment, for example with `python -m pip install Pillow` in the
dedicated environment above. Leave this option off for text-only viewing.
It gives the display no permission to start jobs. Only use trusted job
files and current image decoders.

On idle Home, the companion shows the first top-level local job in name
order, skipping folders and mounted media. It updates the case light
button from the confirmed output. Tap a fully displayed picture to open
that upload's preview or plate list. Home shows the default plate.
A file replacement invalidates the shortcut. The
normal print button, permission checks and selection timeout still apply.
The 2.1.3 `refresh_page_main` routine sets the light on `b0`, the file
name on `t3` and the artwork on `cp0` with `q0`. The Home click handler
checks the first file on button 3.

After a confirmed selection, the panel requests the upload revision
and, for a numbered row, the plate index. A missing plate image stays
blank even when the default plate has artwork. Icons use the same check.
The bridge prefers a 272 by 272 preview and otherwise tries the largest
available images first. It scales the picture to fit a black square,
encodes it as RGB565 ColPic 3 and atomically replaces one temporary
response in the private runtime directory. Missing or rejected images
leave the name and estimate visible. The printer process checks the
revision, symbols, palette, run lengths and pixel count before writing.
Neither filenames nor uploaded bytes become serial commands.

The host clears and hides `cp0` on entry. It sends up to two 2048-byte
fragments per confirmed, quiet refresh at 115200 baud. Touches take
priority and the picture becomes visible only after the last fragment.
A changed selection or service, leaving the preview, or an active print
ends transfer. Detailed pictures can take several seconds. The 60-second
selection deadline still applies. Check the full filename before printing.

The 2.1.3 `refresh_page_preview` and `send_cmd_cp_image` routines establish
the component and command framing. The stock client temporarily raises
the baud rate. This bridge keeps the existing speed to avoid losing the
control channel during a partial transfer. The independent
[encoder](panel_images.py) matched the cached ARM64 `ColPic_EncodeStr`
output byte for byte on eleven synthetic pixel patterns with up to
1024 colours. The reference matches the [recorded library digest](../../analysis/firmware/lineage/key-files.json).
The independent renderer reduces larger palettes to 3/4/3 bits per
channel. No stock encoder or conversion script is distributed.
[Wire tests](../tests/test_panel_thumbnails.py) and a packaged Klippy
replay check host output. Physical rendering, transfer timing and panel
buffer capacity remain unverified.

### File-list icons

On an isolated bench, add `--panel-file-icons` to `--panel-thumbnails`
to try the six page 4 slots. This separately enables binary transfers
to the panel's temporary `ram/file0.jpg` through `ram/file5.jpg`.
It clears those slots when the visible list changes. Leave the option
off during normal operation until wire timing and display behaviour
have been verified on the paired resource.

The bridge prefers a 96 by 96 preview and creates a fresh baseline JPEG.
It reduces detail as needed to fit one 2,034-byte payload. Empty rows,
unsupported images and stale replies receive no upload. At most one row
transfers per quiet refresh. A missing or unexpected acknowledgement
after entering binary mode stops the panel session. The companion sends
an abort sequence and does not resend the image. Check the screen before
using the panel again.

In the 2.1.3 export, lines 40700–40788 select the 96-pixel file artwork,
153875–153930 assign the six RAM filenames and 154138–154274 describe
the packet sequence. The [wire tests](../tests/test_panel_thumbnails.py)
check the first packet, CRC-16, interruption and acknowledgement handling.
The [packaged replay](rehearsal.py) uses a simulated display. It cannot
verify the physical display's response framing or RAM capacity.

### Settings tabs on the 2.1.3 panel

Enable USB diagnostics or [panel restarts](#restarts-from-the-213-panel)
to open Settings on System from idle Home. Otherwise Settings opens on
More if enabled, or on the version display if only Network is enabled.
From these tabs you can return Home, open Controls or browse Files. Only an enabled feature
opens its corresponding Network or System tab. Wait for an outstanding
export or restart request to finish before changing tabs.

By default the Update tab shows the independent base package version
and disables both update actions. The number does not identify the
panel resource or companion revision. The optional
[offline system update](#offline-system-update-from-the-213-panel)
uses the installed version from the local inventory instead.

The 2.1.3 click handler maps tabs 0 and 3 to pages 21 and 31. The
companion leaves those pages to the existing panel resource, as the
stock page refresh loop does. No language setting is written to the
host. Check the artwork and language behaviour on a dedicated bench.

### Offline system update from the 2.1.3 panel

Anyone with access to this panel can request the prepared system update.
Enable it only on an attended bench with an independently verified release.
Use `--panel-updates --control --library /private/jobs` and configure the
[local update manager](#local-update-manager) with a `system` record.
The panel can select only that component. It cannot request recovery,
a full update, other components, a URL or the stock installer.

1. From idle Home open Settings and select Update. Page 32 displays
   the installed system version. A busy or unavailable inventory shows
   `Check host`. Both version strings must fit in 16 ASCII characters.
2. Tap the offline check. On page 66 wait for the confirm button and
   check the entire target version. Back returns without installing.
   If the versions match, the screen reports `Up to date`. A stale
   selection must be opened again. The confirmation expires in 30 seconds.
3. Confirm once. The bridge checks the saved inventory including recovery
   versions, obtains a cold idle reservation from Klippy for the same
   connected panel and checks the inventory again before starting.
   Any change invalidates the selection. Keep the release immutable for
   the entire operation. The display cannot verify its contents.
4. Wait for `Installed` or `Check host`. The former means that the local
   installer reported the expected version and returned control. It
   does not establish activation, successful boot or hardware readiness.
   On failure or timeout inspect the host before another attempt. Leaving
   the screen does not stop an accepted installation. An uncertain
   installer process can leave Klippy locked.

The 2.1.3 xindi export writes the version to `t6` (lines 49564–49619).
Widget 6 opens the offline check and widget 7 the online path
(158377–158420). Page 66 uses `t7`, `t8` and `b6` for availability
(46086–46148) and widgets 6 and 7 for install and back (159691–159735).
The independent bridge keeps the result on page 66. The labels and
confirmation timeout are independent choices. Check text clipping and
touch behaviour on the actual resource. Online updating remains disabled.

### More settings and material notices

Add `--control --panel-more` to the bridge for page 33. Tap Settings on
idle Home, then More if System opened first. Wait for each change to
appear before pressing again. A change requires a fresh view of the same
idle printer and panel. A concurrent client edit can invalidate a press.

| Setting | Effect |
| --- | --- |
| Sound | Shares `general.sound` with [QIDI clients](#qidi-client-preferences). The beeper also requires the separate permission below. |
| Material notices | Switches both groups off when either is enabled. Tap again to enable both. |
| File pictures | Switches [file-list icons](#file-list-icons) on or off. Only available with both `--panel-thumbnails` and `--panel-file-icons` on a bench. Home and preview images are independent. |

With More enabled, local clients can query or subscribe to
`output_pin sound`. Its `value` is the same preference as `general.sound`,
reported as 1.0 or 0.0. The bridge accepts the single commands `beep_on`
and `beep_off` through `printer.gcode.script` or `POST /printer/gcode/script`.
They set that preference and never drive a pin or start a tone. Neither
the instantaneous beeper level nor a general pin write is exposed here.
The 2.1.3 xindi export sends those macros at lines 42226–42261 and reads
the numeric flag at 72560–72580 and 77954–77963.

Use a persistent `--library` to retain changes across restarts. Only Sound
is part of client preference backups. The startup wizard and factory
restore controls are hidden. In stock 2.1.3, widget 8 opens the restore
confirmation on page 94 (xindi lines 160445–160452 and 46158–46174).

With [panel starts](#browse-on-the-213-panel) enabled, a checked job
started here can show page 6 for PLA or PETG and page 7 for ABS. The
bridge checks the first `filament_type` or falls back to `filament_name`.
The notice only appears once the corresponding staged file is printing.
Printing continues while it is visible. Dismiss it, silence that material
group for future jobs, or wait five seconds. A pause or runout takes
priority. Jobs started by a remote client skip this prompt.

Only add `--panel-chime` on a bench with the commissioned beeper output
(`U_1:PA2`) verified. With Sound enabled the bridge requests two 500 ms
pulses separated by 500 ms when it observes the same job move from
printing or paused to complete or cancelled. This includes client starts.
Klippy checks the connected panel, job identity, idle SD card, command
and feed state, and zero heater targets before scheduling the pulses.
Very short jobs can finish between samples. A missed or refused signal
is never retried. The file-output replay checks scheduled transitions.
It cannot verify the physical output or audible timing.

The 2.1.3 xindi export shows the More controls at lines 158440–158569,
their pictures at 49693–49875, material selection at 45778–45846 and
dismissal at 157602–157650. The pulse pattern follows `PRINT_END`,
`CANCEL_PRINT` and `BEEP` in the earlier stock macro configuration.

### Network view on the 2.1.3 panel

Add `--panel-network` and [choose interfaces](#network-interface-reporting)
with `--network-interface wlan0`, `--network-interface eth0` or both.
This makes the selected addresses visible to authenticated dashboard
clients and anyone at the panel. No `--control` permission is needed.
The panel uses the bridge host's addresses, so run it on the printer.

From idle Home, tap the network icon. Page 62 shows the first selected
non-link-local IPv4 address for Wi-Fi or Ethernet. `NULL` means there is
no usable address for the selected interface. Buttons 6 and 7 change
the view only. Home returns to page 3. With diagnostic export or panel restarts enabled,
the System and Network tabs switch between pages 29 and 62.

The 2.1.3 `go_to_network` routine at `0x6286cc` opens page 62.
`refresh_page_network` at `0x643e94` sets the interface buttons and the
`t7` address field. The default view hides the network name and account
controls. [Local user administration](#panel-local-accounts) is opt-in.
Scanning and joining require [separate permission](#panel-wi-fi-setup).
The optional [Link pairing flow](REPORTING.md#pair-a-link-account-from-the-panel)
requires a separate authorised signer, HTTPS service and pinned broker.
Alternatively, [enable the MQTT switch and Server list](REPORTING.md#mqtt-regions-on-the-213-panel)
for preconfigured broker profiles. This controls the bridge's reporting
session. It leaves the printer's LAN interfaces, firewall and local access
unchanged. LAN-only isolation remains unavailable.

### Panel network diagnostics

To enable the test on page 62, add `--control --panel-network`,
`--network-interface eth0` or `--network-interface wlan0` and
`--panel-network-test /absolute/path/to/test.json`. Use a private
[device report profile](REPORTING.md#periodic-https-device-reports)
listing only enabled interfaces. This option uses the profile's HTTPS
origin and trust roots independently of reporting and account pairing.
Choose a service you have permission to contact. Install `iproute2`
and `iputils-ping` on the Linux bridge host.

From idle Home, open Network, choose an interface with an IPv4 address
and tap the test button. Page 106 displays two independent results.

* The router result measures one IPv4 echo to the selected interface's
  default gateway. Missing or ambiguous routes, blocked echoes and
  missing permissions can all cause failure.
* The server result measures connection setup including name resolution
  and TLS certificate verification from the selected local address.
  Linux chooses the route. No HTTP request or credentials are sent.
  A successful handshake does not verify account or service availability.

Back or a change of settings tab cancels further checks. A running operation may finish. The bridge
discards the result if the address or printer session changes. Wait five
seconds between starts. The panel stops waiting after 15 seconds.
This does not change the firewall, routing or network configuration.

The 2.1.3 xindi export maps Network button 22 to page 106 in
`decompiled.c` lines 159497–159499 and Back to button 9 at 160817–160819.
Lines 56233–56487 and 56623–57104 show the two delay fields, activity
indicators, failure labels and interface display. The bridge uses an
operator-selected TLS endpoint for the second measurement. Replays
used synthetic routes and a loopback TLS service.

### Panel Wi-Fi setup

For first-time setup on a dedicated Linux host, add
`--control --network-interface wlan0 --panel-network --panel-wifi`
to the bridge. Leave these options off on a shared Wi-Fi interface.
The bridge needs a private runtime, a paired idle 2.1.3 display, access
to the dedicated `/run/wpa_supplicant/wlan0` control socket and an
existing DHCP client. Keep the host accessible by another route during
setup. The bridge does not start a supplicant or a DHCP service.

1. Open Network from Home and select Wi-Fi. Tap the scan button.
   The panel shows five rows at a time. Use the arrows or refresh.
   It lists up to 50 distinct, panel-safe ASCII names advertising
   WPA2-Personal with CCMP. Hidden networks, open networks, enterprise
   authentication and WPA3-only access points are unsupported.
2. If the interface is disconnected and has no profiles, select a row.
   Check the name on the keyboard, then enter an 8–63 character printable
   ASCII passphrase. Return to the list to cancel before submitting.
   A scan expires after two minutes. Refresh to try again.
3. Wait for the network page to return. A successful join requires the
   selected profile, a completed association and a usable IPv4 address
   within 15 seconds. The current name appears with the address for up
   to two minutes after a scan or join. The error page offers another scan.
   The bridge requests removal of the newly allocated profile if setup fails.
   Inspect the supplicant after a lost reply or interrupted setup.

By default the profile lasts for the supplicant session. Add
`--panel-wifi-save` only on a dedicated instance with `update_config=1`
and a private writable configuration. Successful setup then requests
`SAVE_CONFIG`, which rewrites the supplicant configuration. Keep a backup.
The passphrase arrives in clear text on the panel UART. The panel process
derives the WPA2 key locally. Treat the key, UART, control socket and saved
configuration as sensitive. The private panel catalogue can contain nearby
network names. Neither the key nor the passphrase is included in it or in
the session report.

To allow disconnection, also enable `--panel-wifi-forget`. Scan again.
The forget button appears on the first page only for a single connected
profile marked by this workflow. Saved profiles require the save option
as well. Confirm on page 111 or go back to cancel. Confirmation checks the
scan, current profile ID, name and marker again. Removal drops the link
immediately. A failed save can leave a profile on disk after disconnection.

The stock 2.1.3 click handler uses page 62 button 8, page 22 buttons
6–8, 10–15 and 17, and page 111 buttons 0 and 1. Its keyboard handler
at `0x797c30` receives the page 22 row from page 23. The
[panel replays](../tests/test_panel_files.py) exercise the gestures and
the [supplicant tests](../tests/test_panel_wifi.py) use local datagrams.
Physical keyboard framing, radio association, DHCP and reboot persistence
still need bench verification.

### Restarts from the 2.1.3 panel

To allow anyone at the connected panel to request a restart, add
`--control --library /private/jobs --panel-restarts` to the bridge
on a commissioned printer. Use a persistent private library.
API callers need their own [client restart permission](#service-and-host-maintenance).
The panel option grants no host power, software update or USB access.

From idle Home, open Settings → System. Press once. Widget 7 requests
a Klipper restart. Widget 8 requests a firmware restart, which runs the
Klipper controller restart sequence without installing firmware. The
2.1.3 xindi export maps these buttons in `decompiled.c` lines 158246–158307
and sends the corresponding commands in lines 42069–42118.

Both operations require a ready, cold, idle printer with no selected file.
The bridge checks ownership. Under the command lock, Klipper checks the
original touch time, panel and service identities, job state, motion,
heater readings and Box activity again. A pending request hides the
buttons. If the bridge declines or the acknowledgement times out,
the buttons can reappear. Check actual printer state before trying again.
There is no automatic retry. The error and shutdown screen (30) remains
unsupported.

After acceptance the bridge waits for a new instance with the expected
predecessor, profile and restart reason. Reconnect clients after the
bridge reopens. The packaged `panel-restarts` scenario checks both
operations with simulated controllers and a replayed display. Test actual
controller reset, screen reconnection and supervision on a dedicated bench.

### USB diagnostics from the 2.1.3 panel

To enable export, add `--control --panel-diagnostics /media/PLUS4`
to the bridge on a commissioned panel host. Replace the path with the
absolute root of a dedicated writable mounted volume. Use a different
mount from the read-only job directory. The operator mounts the
diagnostics drive separately and must provide write permission for the
service user. The panel request cannot select a path.

From Home on an idle printer, open Settings and press the log export
button once. The bridge checks the paired panel, sample age, current job
and mount boundary. On success, page 51 confirms a new
`QD_Log/plus4-<random>.json` file. Page 52 indicates failure or no
confirmation within ten seconds. Check the drive before trying again.
A timeout does not cancel a write already under way. A failed write can
leave a partial file. Use the return button to go Home.

Each report includes UTC time, uptime, print state, temperature samples,
aggregate job outcomes, storage, Box, recording and MQTT status, local
notice titles and any enabled network counters. Review reports before
sharing them. The export excludes filenames, raw logs, account data,
network addresses and credentials. It performs no external network test.
Export alone leaves both restart buttons disabled. This export does not
require `--panel-start` or `--manual`.

The 2.1.3 `xindi` click handler dispatches widget 6 on pages 29 and 30
to `print_log` and widget 0 on pages 51 and 52 to Home.
`go_to_reset` at ELF address `0x628650` selects page 30 for shutdown or
error. The independent bridge opens only the ready page 29. See the
[stock export analysis](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md#usb-log-export).

### Mounted USB jobs

Add `--usb /media/plus4/reviewed` with the absolute path of a dedicated
folder on an already mounted drive. By default the operator controls
mounting and ejection outside the bridge. For automatic insertion see
[Managed USB drives](#managed-usb-drives). Use a read-only mount with only trusted
jobs. The folder may be absent when starting the bridge. The scanner
checks again about three seconds after each pass. It does not run
installers, follow symbolic links, traverse other filesystems or modify
the source. The configured path is trusted even when media changes.
Do not enable this on an unattended or publicly accessible USB port.

The scanner reads regular, single-link `.gcode` files and the
[prepared plates](#saved-3mf-plates) of `.3mf` files. The bridge's native or Studio setting applies.
It skips hidden entries and limits a scan to 4,096 entries, 256 jobs
and 16 path components including `USB`. The temporary cache holds up
to 512 MiB of prepared jobs. Allow additional runtime space for SQLite,
thumbnails, conversion and staging. `GET /server/info` warns about an
incomplete scan. Correct invalid files on the source before retrying.

- The virtual folder `gcodes/USB` is reserved in this mode. Move any
  existing local folder of that name first. List files, fetch metadata,
  download prepared jobs or browse the panel as for local jobs. On the
  panel, `NO USB` indicates an unavailable folder.
- With controls enabled, start a reviewed job using a name such as
  `USB/parts/cube.gcode`. With `--panel-start` the same preview and start
  checks apply to the USB tab. The bridge checks the source identity
  before staging and again before dispatch. The job runs from a separate
  local copy. Removal after dispatch cannot change the running file.
- To retain or queue a job, first copy it to an unused local filename.
  For example, POST `{"source":"gcodes/USB/cube.gcode","dest":"gcodes/cube.gcode"}`
  to `/server/files/copy`. Copies preserve the import profile and previews.
  USB folder copies, moves, edits and deletions are unavailable.

### Managed USB drives

For an operator-selected Linux USB drive, use
`--control --usb-mount /media/plus4 --usb /media/plus4/reviewed`.
The mount point must already be a dedicated directory. The job folder
may be the mount point itself or a directory under it. Keep the service
runtime, job database and diagnostics drive separate. Run the bridge
as an unprivileged account with permission to use the system mount tools.

This option requires one matching entry in the root-owned `/etc/fstab`.
An example for a dedicated FAT partition follows. Replace the example
device link and numeric account IDs with local values. The bridge never
edits this file.

```text
/dev/disk/by-id/usb-Example_Station-0:0-part1 /media/plus4 vfat noauto,user,ro,nosuid,nodev,noexec,uid=1000,gid=1000,umask=0077 0 0
```

Use plain paths without whitespace or escapes. For `vfat` and `exfat`
the numeric ownership and mask options are optional. For `ext4` use
`noload` in their place. Keep the six options before `uid` and both
trailing zeros. Only connect trusted media. A device name alone cannot
authenticate a drive.

The scanner attempts one mount per observed insertion. It checks the
partition number, filesystem, read-only flags and Linux mount ID before
reading. A missing drive never falls back to the underlying directory.
Reinsertion invalidates the old file selection. A matching pre-existing
mount remains under operator control. On orderly shutdown the bridge
tries to unmount a drive it mounted itself.

The following bridge extensions require the operator API key.

| HTTP | JSON-RPC | Behaviour |
| --- | --- | --- |
| `GET /machine/usb/status` | `machine.usb.status` | Return `state`, job folder availability in `online` and a per-mount `token`. Only bridge-owned mounts have a token. |
| `POST /machine/usb/eject` | `machine.usb.eject` | Submit `{"token":"<current token>"}`. Wait for `ejected` before unplugging. The drive stays unmounted until an observed removal and reinsertion or an explicit mount request. |
| `POST /machine/usb/mount` | `machine.usb.mount` | Send an empty object to retry after correcting a fault or to mount again after ejecting. |

An in-progress scan or changed mount can return HTTP 409. Check status
again. A fault or timeout does not confirm removal. Eject unmounts the
filesystem without powering off a USB bus. The bridge never accepts a
device name or path from these requests.

The stock 2.1.3 `detect_disk` routine at `0x62adf0` requests a host
automount service. Page 4 button 7 selects USB files. No separate
panel eject gesture was identified. The [mount tests](../tests/test_usb_mount.py)
use simulated devices and a Linux mount ID check. Actual insertion,
permissions, physical removal and filesystem support need bench testing.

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
`Metadata/plate_N.gcode` member supplies print commands. Local imports
retain each prepared plate's preview when available. Numbering begins at 1
and defaults to 1. Duplicate or missing selections fail. Archive paths
never become host paths. A multipart name never goes into a command.

Up to 256 jobs can live in the library. Uploading the same name replaces
the previous copy in a SQLite transaction. Started jobs run from a separate
frozen copy. Allow space for the database, transaction journal, extraction,
conversion, temporary downloads and the runtime print copy. Deleting a job
can leave database pages allocated for reuse.
A failed start can leave an uploaded file available. Check the status
after an error or disconnect before attempting another start. In automatic
mode a successful response acknowledges the initial feed request. Later
stalls, filament faults and print failures still require monitoring.

## Queue prepared jobs

The bridge implements the [Moonraker job queue](https://moonraker.readthedocs.io/en/latest/external_api/job_queue/)
with automatic transitions disabled. Each start requests one print. Clear
the bed and repeat the normal preparation checks before starting another.
A busy printer refuses the request. Finishing a job, reconnecting the
slicer or restarting the bridge never releases the next job.

| Request | Behaviour |
| --- | --- |
| `GET /server/job_queue/status` | Show ordered entries, elapsed times and `paused` or `starting`. Available in read-only mode. |
| `POST /server/job_queue/job` | Send JSON such as `{"filenames":["case.gcode","case.gcode"],"reset":false}`. Up to 256 entries. A missing file rejects the entire batch. Use an array for names containing commas. |
| `POST /server/job_queue/jump?job_id=ID` | Move one entry to the front. |
| `DELETE /server/job_queue/job?job_ids=ID,ID` | Remove selected entries. Use `?all=true` to clear the queue. |
| `POST /server/job_queue/start` | Check the first file and request a start through the commissioned controls. An accepted request removes one entry. |
| `POST /server/job_queue/pause` | Keep the queue paused between starts. Use print controls to pause or cancel an active job. |

For two plates from the same file, send this JSON to
`POST /server/job_queue/job` or as parameters to `server.job_queue.post_job`.

```json
{"filenames":["pair.3mf","pair.3mf"],"plateindex":[2,1]}
```

An array needs one index per name. A single number or decimal string
applies to every name. Omit the field to use each upload's default.
An unavailable plate rejects the entire batch, including a requested
reset. New tickets with a known plate report its `plateindex` as a string
in status and queue notifications. With a persistent library the choice
survives restarts. Existing tickets retain their original default and
any unresolved start claims.

Queue entries pin a specific upload. Remove all queued copies before
replacing or deleting it. Run one bridge per library. If a start might
have reached the printer without a confirmed reply, the ticket remains
marked `start_uncertain` and blocks further bridge starts even across
restarts with `--library`. Inspect the actual printer and current job
before clearing that ticket. Never retry blindly. An accepted start
does not establish that loading succeeded or the print finished.

## Print history

The bridge follows the [Moonraker history API](https://moonraker.readthedocs.io/en/latest/external_api/history/).
Run one bridge per library. A second process cannot open the same
persistent directory. The bridge samples Klippy once a second, or twice
a second while recording, independently of connected clients. Ongoing print statistics
are saved every 30 seconds and refreshed on history queries. The bridge
also samples on startup and before starting a new job.

Live clients receive `notify_history_changed` after the database commit.
The `added` action carries the job when first seen in progress. A
`finished` event carries the final record, including jobs first seen after
completion and earlier jobs interrupted by a new selection. Pauses and
progress samples do not create extra rows. Reload the history list after
reconnecting. This keeps the stock **Re-Print** tab current during a session.

Fluidd groups entries by filename and sends just that name to reprint.
For a saved local plate or mapped job the bridge adds a label such as
`parts/pair.3mf [Plate 2, T0=1B, T1=1A, run 000002]` in the Fluidd
WebSocket history. The original path stays in metadata and in the
library. Selecting this row looks up that run again and starts the
original revision with its recorded plate and lane numbers. Check that
the correct spools are still installed. A different spool can occupy
the same recorded lane. A renamed or replaced file, missing run or
incompatible lane assignment prevents the reprint. Open Jobs for a new
selection instead.

| Request | Behaviour |
| --- | --- |
| `GET /server/history/list` | Query `start`, `limit` (default 50, maximum 1000), `order=asc` or `desc`, and exclusive `since` and `before` Unix timestamps. |
| `GET /server/history/job?uid=ID` | Get one job, its print times, reported filament use and original metadata. |
| `DELETE /server/history/job?uid=ID` | Delete one finished record. Use `?all=true` for all finished jobs. Active jobs and totals remain. |
| `GET /server/history/totals` | Count finished and interrupted jobs and report cumulative durations, longest times and filament use. |
| `POST /server/history/update/one_job_id` | Correct one field of a finished history record. |
| `POST /server/history/reset_totals` | Return previous totals and reset the counters. History entries remain. |

Control mode is required for changes. The bridge records the original
library revision before sending the start command. An upload or a feed
request alone creates no visible print. Paused jobs stay `in_progress`.
After a replacement or deletion, `exists` is false for the old revision.
Local prints started outside the bridge have Klippy's staged filename.
The native log records the SD file size at print start. Polling alone
uses a size only when the selected path matches the current job. The
history response includes `metadata.size` in bytes without the private
path. Original upload metadata takes precedence.

Older seven-field run records remain readable. New records append a
byte count or `null`. Upgrade the resident service and bridge together.
An older reader cannot recover these extended records. When the size
is unknown the API reports `null`. Stock Fluidd displays its minimum
`0.1 kB` for this case. This is not a measured size.

The commissioned print service records native SD starts, completion,
cancellation, errors and Klippy shutdown independently of the bridge.
It records start time once, even across pauses, and samples the final
duration, printing time and filament use before Klippy clears the file.
If only polling data exists, times are estimates from elapsed seconds
and the first observation. A late observation can shift the finish time.

Use `--library` to retain the database across restarts. The bridge matches
the service instance and staged filename to recover the original upload
revision even when the file has already cleared. Repeated imports leave
totals unchanged. A deletion suppresses reimport in that library. Deleting
a history entry or resetting totals leaves the service log intact, so a
fresh library can still import recent runs without their original names.

Each commission keeps up to 128 runs in a private mode 0600 file at
`/var/lib/plus4-box/<profile-digest>.runs`. It contains service and staged
file identifiers, outcomes, times and filament use. A background writer
replaces and syncs the file on start and finish. If storage fails, new
events stay in memory and `GET /server/info` reports a warning once the
bridge observes the fault.

Observation continues across bridge restarts for the same active file
and service instance. After a service restart an unfinished record is
`interrupted` with an unknown end time. The last bridge sample may be
the only progress available. A power cut can lose pending writes, and a
long outage can overrun the 128-run window. History cannot resume jobs
or verify physical extrusion.

### Correct a finished history entry

Use `server.history.update.one_job_id` over JSON-RPC or POST the same
parameters to `/server/history/update/one_job_id` with `--control`.
The stock 2.1.3 display's `update_history_item` (20379–20439) sends
three strings. The matching Moonraker handler is in `history.py`
(379–412). A successful response contains `{"result":"success"}` inside
the normal result envelope.

```json
{"job_id":"00002A","update_fields":"filament_used","update_value":"271.5"}
```

Use a hexadecimal ID from the history list. Fields include `user`,
`filename`, `status`, `start_time`, `end_time`, `total_duration`,
`print_duration` and `filament_used`. Keep the end at or after the
start and printing time within total duration. Only terminal outcomes
are accepted. Active jobs and service identity are protected.

Refresh the list after editing. Filters and ordering follow corrected
start times. A changed filename is a display label with `exists` false
until the original name is restored and its upload is still available.
Corrections stay in the bridge library alongside the original measurements.
They leave the selected file, upload metadata, native run log and
cumulative totals unchanged. Removing a history record also removes its
corrections.

## Timelapse recording

Recording is off unless you supply both a camera and a dedicated private
directory. On Linux, create a new directory on persistent storage outside
the runtime and job library. Run the bridge as the print service owner.
For automatic movies the host needs `nice` and FFmpeg with `libx264`,
the MJPEG encoder and the `trim`, `transpose`, `hflip`, `vflip` and `tpad`
filters on its PATH. These are separate from the firmware package.

```sh
mkdir -m 700 "$HOME/plus4-timelapse"
python3 -I -B /usr/local/lib/plus4-handover/slicer.py \
  --camera mjpeg --timelapse "$HOME/plus4-timelapse"
```

This starts recording even when clients have read-only access. On the first
run the bridge watches the selected SD job for bare `TIMELAPSE_TAKE_FRAME`
commands. Until the first marker it can use Klipper's current layer when
the job reports one. The command only updates a counter. It never moves
the toolhead, waits for a camera or requests a pause. The bridge samples
about twice a second and rechecks the job after camera I/O. Fast markers
can coalesce. A layer change during capture drops that image. Allow for
camera latency and verify framing independently.

- Read `GET /machine/timelapse/settings` or `GET /machine/timelapse/lastframeinfo`.
  The latter reports the frame count, last JPEG path, rendering status and
  errors. The corresponding RPC calls are `machine.timelapse.get_settings`
  and `machine.timelapse.lastframeinfo`.
- With `--control`, POST a JSON object to the settings endpoint or call
  `machine.timelapse.post_settings`. The bridge also accepts the 2.1.3
  display client's empty POST with `?enabled=True` or `?enabled=False`.
  All requests still require authentication. Settings persist. Set `mode` to
  `layermacro` (default) or `hyperlapse` for timed capture. The latter uses
  `hyperlapse_cycle` in seconds (1–3600, default 30). `enabled` and
  `autorender` default to true. `saveframes` additionally exports a ZIP and
  defaults to false. `output_framerate` accepts 1–60 fps (default 30)
  and `constant_rate_factor` accepts 1–51 (default 23).
- With `variable_fps` enabled, the recorder divides the output frame
  count by `targetlength` in seconds (1–3600, default 10) and rounds
  down. It clamps the rate between `variable_fps_min` and
  `variable_fps_max` (1–60 fps, defaults 5 and 60). The movie length
  can therefore differ from the target. Fixed frame rate remains the default.
- `duplicatelastframe` adds 0–300 copies of the last frame to the movie.
  The default is five. These copies count towards the rate calculation.
  `previewimage` defaults to true and exports a JPEG of the final image.
  To retain the earlier independent output set `duplicatelastframe` to
  zero and `previewimage` to false. Neither changes the original JPEGs
  or the ZIP archive.
- `rotation` accepts 0, 90, 180 or 270 degrees clockwise. At zero
  use `flip_x` and `flip_y` independently. As in 2.1.3, a rotation takes
  precedence except that 90 degrees also honours `flip_y`. The movie
  and preview use the same orientation. Custom FFmpeg parameters and
  arbitrary angles are unavailable.
- Completion starts a low-priority H.264 MP4 export. If the bridge
  missed the completion and the SD selection changed, a matching
  completed [native run](#print-history) can still trigger export of
  the latest unfinished recording. This cannot reconstruct missed
  frames. Cancellation, unknown outcomes and errors leave the frames
  unrendered. Before the next recording, use
  `POST /machine/timelapse/render` or `POST /machine/timelapse/saveframes`
  with `--control` to export the latest finished recording. The RPC
  methods use the same names with dots in place of slashes. Only one
  export can run at a time. Check `lastframeinfo` for the outcome.
- Authenticated WebSocket clients receive `notify_timelapse_event` for
  new frames, camera failures, render start, progress and export
  results. Wait for `success` before fetching the result. A progress
  value of 100 can precede publication. Reload `lastframeinfo` and the
  file list after reconnecting.
- Use `GET /server/files/list?root=timelapse` for finished movies,
  JPEG previews and archives, or `root=timelapse_frames` for JPEGs. Browse either root with
  `GET /server/files/directory?path=` followed by the root or frame folder.
  Download `GET /server/files/<root>/<path>` with optional single byte
  ranges. With `--control`, DELETE a finished MP4, preview or ZIP at its
  URL. These are separate files. Disabling previews leaves any previous
  preview in place.

The reference is the 2.1.3 host package's `moonraker/components/timelapse.py`.
Lines 88–104 define the defaults, 633–681 cover timing and orientation,
and 696–837 describe rendering, previews and progress. The independent
bridge uses opaque filenames and omits private paths and command output.

Allow space for both frames and exports. Capture stops at 6,000 images
per job or when storage runs low. The bridge checks for 256 MiB of free
space plus room for the next image or estimated export. Keep separate
backups. Deleting a movie leaves its source images intact. To retire a
collection, stop the bridge, archive the directory including `latest.json`
and use a fresh private directory. Interrupted exports can leave hidden
`.incomplete-` folders which are never served. Keep all recordings private.

## Import a Plus4 preset

The opt-in `--studio-profile` flag requires a recognised Plus4 sequence
on every upload. It handles the early tool selection in
[QIDIStudio](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/resources/profiles/X%204%20Series/machine/Qidi%20X-Plus%204%200.4%20nozzle.json)
and the later selection after `G4 P3000` in
[QIDISlicer](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/resources/profiles/QIDITechnology.ini#L7522-L7542)
and the OrcaSlicer Qidi profile bundle 2.4.0.24. The checks cover the
command sequences only. Confirm nozzle size, hardware, material and
geometry separately. Preview a plain job offline first. Use a new output path.

```sh
python3 -m unofficial.handover.studio start-auto sliced.gcode review.gcode
```

Use `start` for a single spool with initial tool 0. In `start-auto` the
preset can begin on any mapped tool from `T0` to `T3`. The `EXTRUDER`
index in `PRINT_START` must match the initial tool selection. The importer
sets absolute XYZ and relative extrusion before the first model move.
A bare `M0` waits for buffered moves with `M400` before `PAUSE` and needs
a regular resume. Timed variants are rejected.

Both [Studio](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/libslic3r/GCode.cpp#L2776-L2783)
and [QIDISlicer](https://github.com/QIDITECH/QIDISlicer/blob/988f4198021ce0b5907636a146f83481aa7daf89/src/libslic3r/GCode.cpp#L1230-L1249)
can generate commands outside the machine preset. These rules apply.

- Object definitions with a centre and polygon and initial fan settings
  follow the native start and tool selection. Fan P1 maps to the part fan.
- A leading `DISABLE_BOX_HEATER` and `BOX_TEMP_SET VT0=0 VT1=0` are
  consumed during translation. Only zero targets are accepted. If a
  tool table is supplied it must list each selected tool exactly once.
- The latest `M73 P` progress and optional `R` minutes survive each block,
  including a tool change. Silent mode, next stop and remaining change
  counters are recognised but unavailable on the independent display.
- For late tool selection the repeated bed, hotend and chamber targets must
  match `PRINT_START`. QIDISlicer's three flush segments and two fan
  restores must match its own cutter sequence and final X-only park line.

The importer requires the complete recognised shutdown block. It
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
The independent service controls travel and purge distances. By default
the importer requires one print temperature. With a commissioned
[material table](README.md#commissioned-materials), the bridge checks the
opening target and the paired `M104` and `M109` return commands against
the respective tool targets. The slicer's temporary flush target is
discarded. The standalone converter still expects one temperature.
Unrecognised profile variants, timelapse parking moves, relative XYZ
movement and supervised changes are outside this importer. Conversion alone does not
establish printability. Review the complete output including all geometry,
temperatures, travel clearances and any custom G-code before use.
