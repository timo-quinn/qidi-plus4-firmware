# Stock 2.1.3 compatibility

The [alpha.18 ARM64 host release](INSTALL.md) combines the independent firmware
and [handover supervisor](handover/README.md) in one ZIP. The installer and
stock-first recovery have been exercised on fixtures and virtual machines. The stock reference is [Plus4 2.1.3](../docs/firmware/FIRMWARE-2.1.3.md).
A successful replay establishes software behaviour with synthetic inputs.
No row here certifies physical operation or endorsement by QIDI.

| Area | Independent implementation and evidence | Missing or unverified |
| --- | --- | --- |
| Host and controllers | [Pinned builds](README.md), simulated MCU streams and [host handover](handover/README.md) with stock-first rollback and [explicit two-controller commissioning](handover/README.md#printing-without-a-box) | Clean operating system installation, production controller updates, cold boot, actual power interruption and field rollback |
| Printing | [Commissioned profiles](printer/README.md), [attended cold homing, Z tilt and mesh sequence](handover/README.md#attended-cold-preparation), [attended preparation and single-spool start](handover/README.md#attended-preparation-and-start) or [automatic Box start](handover/README.md#attended-box-preparation-and-start), heater limits, fans, virtual SD, pause, cancel, manual filament changes and attended continuation after process loss for [external spools or a confirmed lane](handover/README.md#interrupted-external-spool-jobs) and [automatic Box jobs](handover/README.md#interrupted-automatic-box-jobs) | Physical mesh-to-station travel, heated probe accuracy, thermal compensation, factory calibration and self-tests, chamber and probe qualification, recovery on actual power loss and mid-transfer recovery |
| Multicolour | [Standalone QIDIStudio load, change, unload and opt-in eject](handover/SLICER.md#standalone-box-controls), [automatic feed and service](handover/README.md#automatic-multicolour-printing), [per-tool nozzle targets and purge lengths](handover/README.md#commissioned-materials), calibrated directional purge, active runout recovery, [QIDIStudio automatic reload and persistent spare selection policy](handover/SLICER.md#automatic-reload) and [automatic final unloading](handover/README.md#automatic-unloading-at-print-end) with [client flow stop](handover/SLICER.md#stock-local-print-options) in file-output tests | Physical transport, cutter and encoder qualification, physical verification of material transitions, physical spool ejection and winding, automatic spool identification and multiple live Boxes |
| Box accessories | [Box](box/README.md) input, [opt-in cold insertion and parking](handover/README.md#automatic-spool-insertion), [manual](handover/SLICER.md#read-a-stationary-spool) and [opt-in stationary reads on startup and insertion](handover/SLICER.md#automatic-stationary-reads) from a retained Box, [opt-in climate and thermistor monitoring](handover/README.md#box-and-panel-options), [local material catalogue import](handover/SLICER.md#qidi-client-library-and-materials), [client refill groups](handover/SLICER.md#refill-groups), [441-field Box status with V1 compatibility defaults and manual 0.4 mm preset labels for Box and external spools](handover/SLICER.md#box-status-and-material-labels), [panel and QIDIStudio dryer replay](handover/SLICER.md#stock-dryer-request-replay), [retained Box fan tests](handover/README.md#retained-box-fan-checks) and [sensor loss alerts](handover/SLICER.md#printer-announcements) | Physical buffer and secondary switch readings, warning display, physical antenna mapping, rotating scans and identification of two spools sharing a reader, physical insertion and parking, heated drying and fault response on the actual hardware |
| Touchscreen | [2.1.3 session replay](screen/README.md), status, [Quiet speed toggle](handover/README.md#box-and-panel-options), [speed and flow keypad](handover/README.md#print-keypad), [attended manual controls](handover/SLICER.md#manual-controls-on-the-213-panel), [operator-released resume with an external spool or armed lane](handover/README.md#box-and-panel-options), change prompts, cancellation and [local file browsing, preview, recording switches and opt-in print starts](handover/SLICER.md#browse-on-the-213-panel) plus [standalone levelling from Adjust](handover/SLICER.md#standalone-levelling-from-adjust) with [optional bed heating and keypad entry](handover/SLICER.md#heated-levelling) or [levelling before print with probe cancellation](handover/SLICER.md#panel-levelling), [mounted USB jobs](handover/SLICER.md#mounted-usb-jobs) with [optional insertion and authenticated eject](handover/SLICER.md#managed-usb-drives), [settings tabs and base version](handover/SLICER.md#settings-tabs-on-the-213-panel), [offline system updates](handover/SLICER.md#offline-system-update-from-the-213-panel), [network status](handover/SLICER.md#network-view-on-the-213-panel), [local user management](handover/SLICER.md#panel-local-accounts) and [opt-in first-time WPA2 setup and confirmed profile removal](handover/SLICER.md#panel-wi-fi-setup), [filtered USB diagnostics](handover/SLICER.md#usb-diagnostics-from-the-213-panel), [Home and preview artwork](handover/SLICER.md#panel-thumbnails), [bench-only file-list icons](handover/SLICER.md#file-list-icons) and [external spool labels, Box status and opt-in lane service](handover/SLICER.md#box-page-on-the-213-panel) plus [automatic reload settings](handover/SLICER.md#automatic-reload-on-the-213-panel) | Requires the existing panel resource. Physical artwork rendering, RAM transfer timing, physical USB mount and eject, complete settings, physical keyboard and account onboarding, physical Wi-Fi setup, calibration and accessory screens lack end-to-end coverage |
| Desktop slicers | [QIDI UDP and Bonjour lookup](handover/SLICER.md#qidi-local-discovery), [slicer bridge](handover/SLICER.md) probes, [OctoPrint status, upload, selection and restricted commands](handover/SLICER.md#octoprint-compatibility), [QIDI client plate listings, saved object flags and totals](handover/SLICER.md#qidi-client-library-and-materials), HTTP job uploads and [multi-plate 3MF selection](handover/SLICER.md#saved-3mf-plates), an optional persistent library with job and folder moves and copies, [metadata rescans](handover/SLICER.md#rescan-saved-jobs), [ZIP exports](handover/SLICER.md#export-a-collection), [batch deletion](handover/SLICER.md#batch-removal), [SD history recovery across bridge outages](handover/SLICER.md#print-history) and attended queue, embedded PNG and JPEG previews and [QIDIStudio active and saved plate artwork](handover/SLICER.md#qidistudio-plate-previews), [live print phases](handover/SLICER.md#live-print-phases), [transfer progress](handover/SLICER.md#remote-start), [live client preferences and nozzle size](handover/SLICER.md#qidi-client-preferences), pause, resume and cancel. [Plus4 preset import](handover/SLICER.md#import-a-plus4-preset) handles early and late tool selection, object geometry, progress, fan routing and multicolour changes | Desktop application verification, additional preset variants, physical LAN and multicast testing, direct device integration, additional preview formats, automatic queue transitions and history beyond the 128-run recovery window or before a pending write reaches disk |
| Web and camera | [Read-only Moonraker queries](moonraker.py) and a commissioned [HTTP and WebSocket bridge](handover/SLICER.md#json-rpc-and-live-status) with JSON-RPC, [printer announcements and QIDIStudio incident updates](handover/SLICER.md#printer-announcements), [agent and service notifications](handover/SLICER.md#agent-events-and-service-status), [Klipper shutdown and connection events](handover/SLICER.md#klipper-connection-events), status subscriptions, [optional local dashboard](handover/SLICER.md#local-dashboard), [Fluidd preferences](handover/SLICER.md#dashboard-preferences), [QIDI client preferences](handover/SLICER.md#qidi-client-preferences), [local preference backup, restore and library compaction](handover/SLICER.md#preference-backups), [live print history](handover/SLICER.md#print-history) with [finished job corrections](handover/SLICER.md#correct-a-finished-history-entry), [attended motion, heat, tuning and single-spool object exclusion](handover/SLICER.md#manual-controls), [live endstops](handover/SLICER.md#live-endstops), [attended tramming, cold or heated calibration and session profiles](handover/SLICER.md#levelling-from-fluidd), [temperature history](handover/SLICER.md#heater-and-fan-graphs), [opt-in network addresses and traffic counters](handover/SLICER.md#network-interface-reporting), [serial, USB and video device listings](handover/SLICER.md#local-device-listings), [sensor readings, Box humidity history and change notifications](handover/SLICER.md#moonraker-sensor-queries) and file and queue notifications. [Camera discovery, JPEG and MJPEG](handover/SLICER.md#live-camera) with [saved client views](handover/SLICER.md#saved-camera-views) from a local service or direct V4L2 input and [layer and timed recordings](handover/SLICER.md#timelapse-recording) with target duration, orientation, JPEG previews, progress notifications, MP4 and ZIP export | Configuration editing, unrestricted tuning ranges, complete Moonraker API, physical camera timing, motion-synchronised parked timelapse, network setup beyond dedicated first-time WPA2 provisioning |
| Mobile and remote services | [Read-only MQTT discovery, queries and subscription IDs](handover/REPORTING.md#read-only-broker-queries), [model configuration over HTTP, JSON-RPC and optional MQTT](handover/SLICER.md#model-configuration), [Print event notifications](handover/SLICER.md#print-event-notifications), [opt-in HTTPS status reports with local binding-loss handling](handover/REPORTING.md#periodic-https-device-reports) and [MQTT reporting](handover/REPORTING.md) from packaged Klippy and separate TLS tests of presence, job summaries with local ID fallback and focused status including [Box telemetry](handover/REPORTING.md#box-subscriptions) and [opt-in spool labels](handover/REPORTING.md#share-assigned-material-labels) on a loopback Mosquitto broker. [Opt-in agent broadcasts](handover/REPORTING.md#agent-broadcasts) to the bound user over TLS. [Remote job downloads and starts](handover/SLICER.md#remote-start) from a trusted HTTPS origin with plate selection, UID tracking and Box checks. [Opt-in broker job commands](handover/REPORTING.md#broker-job-requests) with correlated acknowledgements, job-specific pause, resume and cancel, [opt-in reconnection to active jobs](handover/SLICER.md#reconnect-to-an-active-remote-job) and [account-restricted panel pairing for broker jobs](handover/REPORTING.md#paired-job-requests) | Live account pairing, device registration, QIDI broker and cloud job interoperability, app delivery of notifications, P2P video, remote control and update service interoperability |

## Local RPC coverage

The 2.1.3 xindi export lists 100 distinct method names in
`decompiled.c` lines 15916–16216, counting `machine.update.status`
once. With a simulated service behind the [bridge](handover/bridge_rpc.py),
all 100 names reach a recognised route. The [inventory test](tests/test_client_routes.py)
includes a deliberately unknown method and counts a permission or
parameter error as recognition. It cannot measure client compatibility
or establish that the stock configuration enables every listed module.

| Interface | Offline evidence |
| --- | --- |
| [Per-job Box assignments](handover/SLICER.md#per-job-box-assignments) and [page 121](handover/SLICER.md#assign-lanes-on-the-213-panel) | HTTP, JSON-RPC, loopback HTTPS downloads and panel replay with reversed tool numbers, material and colour suggestions, and manual swaps. One commissioned Box, up to four distinct primary lanes. Physical routing, label accuracy and desktop and mobile client behaviour remain unverified. |
| [MQTT controls](handover/REPORTING.md#local-broker-controls) | Connect, disconnect, select a provisioned region, publish and subscribe once over a disposable TLS broker. [Network and Server panel replays](handover/REPORTING.md#mqtt-regions-on-the-213-panel) cover pagination, shared client and panel selection, restart persistence, stale gestures and binding loss. Vendor regions and physical panel behaviour remain unverified. |
| [Extension requests](handover/SLICER.md#agent-events-and-service-status) | Target an agent over a WebSocket, match replies by connection and ID, reject forged responses and expire pending calls. |
| [Announcement feeds](handover/SLICER.md#printer-announcements) | Add, remove and refresh HTTPS subscriptions, recover the cache and retain local incidents independently. |
| [Local accounts](handover/SLICER.md#local-accounts) | Create, list, identify, reset, change passwords and delete accounts. Exercise login, refresh, logout and revocation over HTTP, WebSockets and the camera stream. |
| [Optional power and WLED controls](handover/SLICER.md#case-light-and-wled) | Case-light output through a Klipper device and WLED status and commands through a loopback HTTPS fixture. |
| [Service and host maintenance](handover/SLICER.md#service-and-host-maintenance) | Packaged bridge, Klippy and firmware restarts, service and host power requests with simulated system commands, supervisor lock transfer and refusal cases. [System page 29](handover/SLICER.md#restarts-from-the-213-panel) requested both cold restarts in packaged Klippy with synthetic controllers. Error-page recovery and physical controller reconnection remain unverified. |
| [Local update manager](handover/SLICER.md#local-update-manager) | Status, component and full updates and recovery against an installer fixture. Packaged touchscreen staging from alpha.16 to alpha.18 and JSON-RPC rollback after a bridge restart cover the inactive host store. Live ownership changes require hlab. Version mismatches and unconfigured installer units fail. |

The inventory covers method names referenced by one client. It excludes
stock service enrolment, transport details, payload variants, measurements
and physical behaviour. A stock client still needs testing with each
supported operation and its actual parameters. The independent package
does not provision site-specific installers or QIDI services.

The [Plus4 network guide](https://wiki.qidi3d.com/en/X-Plus4/Manual/wifi)
describes pairing a signed-in QIDI Link app with a code displayed by the
printer, then using that account in QIDI Studio. The independent
[panel pairing flow](handover/REPORTING.md#pair-a-link-account-from-the-panel)
has been exercised against a synthetic signer, HTTPS event stream and TLS
broker. A decoder read the QR reconstructed from page 28 writes. Replays
covered callback failure, account mismatches, cancellation, local logout,
storage errors and restart.

[Paired job replays](tests/test_pairing.py) sent a start through loopback
Mosquitto after enrolment, fetched the file over HTTPS and reconnected
to the simulated paused job after a bridge restart. A different user
could not complete enrolment. Logout, binding loss during download and
an account change at staging each prevented dispatch. The paired broker
could not pause a direct client job. These tests substitute a printer
endpoint. They cannot verify production broker permissions or motion.

The local dashboard accounts use a separate credential store.
Validation of the online flow
requires an authorised test device and account, confirmation that the
app and desktop see the same device, and a check that unbinding ends
remote access. Keep pairing codes and tokens out of test fixtures.

## Stock dashboard check

The unmodified QIDI Tech Fluidd build from 2.1.3 connected to the bridge
in Chromium with synthetic printer state. Upload and print, progress,
pause, resume, cancel, both interrupts, clear file, reprint and emergency
stop were exercised. Tests also covered the stock dashboard's jog, home,
extrusion, heater, fan, light, speed and flow controls. The client ZIP
remains external. Separate packaged Klipper replays check SD printing,
tuning, manual control, panel and dashboard warmup cancellation and
shutdown with file-output MCUs. The native two-object replay exercised
the stock dashboard command through HTTP and checked simulated motion
for both the excluded and remaining parts.
In the [stock Jobs dialog](handover/SLICER.md#choose-box-lanes-in-fluidd),
Chromium displayed 1B and 1A and sent the two slot choices before the
filename. One simulated start received the swapped tools. The stock
[Re-Print tab](handover/SLICER.md#print-history) kept plates 2 and 10
of one archive separate. Reprinting plate 2 used its own tool order
despite plate 10 being the default. Separate packaged Klippy replays
(`dashboard-mapping` and `reprint-plates`) checked the final position
and Box step packets, including a history selection after a bridge restart.
Neither replay measured filament travel.

In Chromium the stock History tab showed a corrected filename and
`100.0 kB` for a simulated 102,400-byte SD job. The client displayed
`0.1 kB` for a legacy entry with a null size.
With the stock dashboard served by the authenticated loopback bridge,
Chromium decoded 160 × 90 synthetic MJPEG frames in both the configured
camera and a saved view. This check exposed Fluidd's numeric `cacheBust`
parameter on stream requests. Both Sensors and Thermals updated from
24.6 to 31.4 °C without a page refresh when the synthetic extruder
reading changed. This did not use a physical camera or heat a nozzle.

In the [Services menu](handover/SLICER.md#restart-from-fluidd), Chromium
confirmed Klipper and Moonraker restarts. The bridge accepted both
requests with a simulated idle service and refused Klipper Stop.
The browser test intercepted the restart requests. A separate
`dashboard-restarts` replay exercises the bridge, Klippy and controller
restart sequence with packaged Klippy and synthetic controllers.
Reconnection to physical controllers remains unverified.

The 2.1.3 System → Devices dialog in Chromium requested each enabled
group over a read-only WebSocket. The three tabs displayed a synthetic
hardware UART, USB device with a bus address and a camera advertising
1280×720 MJPG. Separate tests used synthetic sysfs links, V4L2 responses
and libcamera objects. No physical camera or port was queried. Hardware
detection on the target system and CAN discovery remain unverified.

On the stock Tune tab, two refreshes changed the synthetic Y endstop
from `TRIGGERED` to `OPEN` while X and Z stayed open. In a separate
file-output replay the bridge returned the same three names and values
as the packaged Klippy webhook after simulated homing. This checks the
data path only. It does not test the drivers or probe on a printer.

In Chromium the 2.1.3 Tools menu sent `Z_TILT_ADJUST`. Tune requested
calibration, saved `Plate A`, removed `default` and cleared the active
mesh. The named row became active after loading and disappeared after
clearing and deleting it. The browser used synthetic mesh data. The
separate `dashboard-level` replay interrupted native probing, checked
that the active surface was empty, trammed, re-homed Z and measured a new
mesh. Packaged Klippy restored both matrices exactly and rejected the
deleted profile. Profiles last only for the session. These tests do not
qualify physical clearances, probe repeatability or heated calibration.

The stock Exclude Object dialog in Chromium listed both synthetic parts.
After confirmation the bridge received `EXCLUDE_OBJECT NAME=LID.STL_1`.
The simulated status update disabled that row and left the current
part highlighted. The browser replay used a synthetic manual command
receiver. The separate packaged replay exercised the Klipper command.
Separate packaged checks exercised the QIDIStudio part fan command and
relative retract, SD bed warmup, material temperature waits and the
Klipper status stack. Client requests used synthetic fixtures.
An offline comparison of the five 2.1.3 `database.py` configuration
handlers matched 136 responses for 17 non-sensitive preferences. The
reference used synthetic requests, an in-memory store and only the
supported defaults. This verifies client storage and response shapes.
It does not test account binding or applying choices to hardware.
An offline comparison with the external 2.1.3 `print_stats_manager.py`
matched all five fields after 12,240 macro commands in an idle fixture.
This covered all 24 main phases, repeat messages, step changes, both
`KEEP_SUB` values and nested push and pop. The independent host gives
actual heater waits, pauses and service operations display priority.
Ten file-output cases exercised standalone load, unload and ejection from
QIDIStudio command fixtures and the paired page 114 replay, a direct
two-temperature lane change with directional purge, interruption during
heating, a stalled extruder pull, a blocked withdrawal and destination
loss before cutting. The tests checked motor packets and heater targets.
The panel replay selected lane B and produced 236 forward and 176 reverse
steps in the synthetic profile. With separate eject limits, a parked
lane stopped at 118 reverse steps. A stuck presence switch latched a fault
at 176 reverse steps. Page 114 load and eject produced 236 forward and
294 reverse steps including withdrawal. These are synthetic packet counts.
Page 133 replays checked persistent
changes against the HTTP and MQTT status views. The existing 2.1.3 panel resource, label
layout and physical event timing still need bench verification.
A second bridge observed the packaged Klipper emergency shutdown.
A Python 3.7 WebSocket replay exercised a simulated transport outage
and a full refresh on recovery of the same service instance. A second
loopback subscription verified that a spool replacement between polls
clears the previous QIDIStudio colour. An HTTP check covered the external
spool label. A loopback TLS broker delivered a manual label through
both Box views and cleared the colour after a simulated spool change.
A subscription test compared two refill groups, a relabelled third
member and removal between polls. The broker replay checked matching
labels and group removal in both Box views.
Panel session tests checked page 113 without a Box and page 114 with a
passive Box, including external spool removal and stale labels. Both
packaged replays assigned an external label through the bridge, checked
the type and RGB565 colour, returned to Controls and resumed a paused
job after permission. Page 113 used only the two printer dictionaries
and produced no Box packet file. Physical handover remains unverified.
All used synthetic material data.
The external 2.1.3 material catalogue also passed an offline import and
reparse check with 43 populated materials, 24 colours and two vendors.
The separate 2.1.3 `filament-0.4.json` import matched all 56 presets
with and without the vendor prefix. A separate reader check resolved
1,032 material and colour combinations from the 43 populated catalogue
positions and 24 colours. Of these, 720 matched a preset by exact name.
The packaged simulation passed synthetic reader replies through the retained
decoder, QIDIStudio command and page 114 RFID controls with no Box steps.
The simulated query replaces the physical reader and MCU transaction.
A delayed reply exposed the lane flag during both desktop and MQTT
sampling. A loopback WebSocket received the update while waiting for its
own read and rejected a concurrent request. The
[QIDIStudio activity view](handover/SLICER.md#qidistudio-box-activity)
also distinguishes forward feed, withdrawal and a fault. File-output
replays compared these fields against controller phases, including
supervised releases during recovery. A separate C++17 test compiled
the linked QIDIStudio JSON field readers, Box parsing loop, reader bit
calculation and activity selector with stand-in data structures. All
18 synthetic responses produced the expected activity and lane mask.
They covered all four reader positions and their resets, feed, withdrawal,
ejection, fault, disconnection and recovery. This did not run the
application. The released desktop's connection handshake, display timing
and physical reader remain unverified.
Two packaged cases covered the saved startup preference with one spool
per reader, page 133 insertion enablement and a single read pair on
reinsertion. Neither case produced Box step packets.
Three further packaged replays exercised a new lane presence edge with
automatic insertion enabled. The first read the stationary tag once
and crossed the shared switch six times with 354 steps each way on lane
B. The second stopped after 176 forward steps without a switch signal.
A client flow stop during the initial wait produced no reads or steps.
All three left heater targets at zero and the guard disarmed. A separate
read-only panel replay checked progress and a latched fault after lane loss.
The packaged simulation exercised a
synthetic preset through the client and panel before automatic loading.
Five offline template checks substituted synthetic values into QIDIStudio,
QIDISlicer and OrcaSlicer Plus4 start, exchange and end blocks and passed
native job preflight, including a 205 °C start and a 215 °C replacement.
A synthetic HTTP upload exercised a temperature change, purge, final
withdrawal and return to the slicer park in packaged Klippy. Separate
replays checked spare recovery, cancellation and unexpected encoder
motion during the temperature wait. These checks do not establish desktop
slicer or cloud interoperability.

The QIDI discovery helper answered both query sizes over loopback and
broadcast in a network-isolated Linux container. A Python 3.7 loopback
check used the discovered IP for authenticated HTTP probes and a WebSocket
status subscription. Both HTTP probes rejected missing keys. The workstation and
gateway modes have not been tested on a physical LAN.

The [Bonjour option](handover/SLICER.md#bonjour-lookup-with-a-port)
answered the slicers' PTR query over isolated multicast loopback, including
a Linux client sharing UDP 5353. The DNS decoders from the linked
QIDIStudio and QIDISlicer revisions, compiled separately from the firmware,
accepted a synthetic reply and returned the expected IPv4 address, port,
model, version and path. This check did not run either desktop UI.

Packaged Klippy reported the selected filename and plate number from
a paused two-plate HTTPS fixture. The bridge returned the matching PNG
in memory. A second bridge reattached to the same paused job with a
new API key. A separate loopback Mosquitto replay recovered the transfer
status, rejected a repeated control ID and accepted new scoped requests
against a synthetic printer. Separate HTTP tests checked saved previews, ambiguous names
and replacement of an active upload. The QIDIStudio device view has
not been exercised against these endpoints.

The [saved 3MF replay](handover/SLICER.md#saved-3mf-plates) imported
two Studio plates into one persistent file. A new bridge listed both
and another selected plate 2. Packaged Klippy checked the selected
geometry, changed from T0 to T1, unloaded and parked. Each simulated
lane emitted 236 forward and 176 reverse steps. Loopback tests also
covered USB copies, folder-specific previews, JPEG-to-PNG conversion,
revision replacement and refusal of a damaged secondary plate on start,
rescan and export.

The [attended queue](handover/SLICER.md#queue-prepared-jobs) replay
started plate 2 after a bridge restart and verified the same tool changes
and simulated step counts. A [panel replay](handover/SLICER.md#browse-on-the-213-panel)
selected plate 12, cancelled levelling during probing, then exercised
Box material suggestions, manual lane assignments and a fresh levelling
start with reversed tool numbering. Separate tests covered plate-specific
icons, stale selections, USB removal and the OctoPrint-compatible select
request. A loopback MQTT query returned the paused local plate number
without the job filename. Plate selection on the panel, queue and
OctoPrint routes is an independent extension. Released clients, physical
rendering and filament transport remain unverified.

The offline timelapse test rendered five synthetic JPEGs into H.264,
then rendered them again with a three-frame hold and 90-degree rotation.
FFprobe checked eight frames at four fps and matching 120 × 160 movie and
preview dimensions. The ZIP retained only the original captures.
A separate replay tested automatic export after a missed SD completion.

Two packaged process-loss replays resumed the same T1 job from its
primary lane and from a commissioned spare. Each emitted 236 forward
and 176 reverse Box steps on the saved lane, then 236 forward on T0.
The missing-spool replay refused release before consuming the record
and emitted no Box steps. A single-lane replay required fresh guard
confirmation and finished without driving the feeder. These tests
replace homing, heater readings,
sensor changes and the motion clock with fixture data.

The [page 56 interruption dialog](handover/README.md#interrupted-prints-on-the-213-panel)
uses the 2.1.3 display controller's resume and clear controls. The independent
implementation requires a live, checkpoint-specific operator release for
a restart and returns through confirmed Home. Packaged process-loss
replays cover external, confirmed-lane and automatic Box continuation,
plus discard and refusal after a transient shared-path change.
Actual power interruption, physical screen behaviour and
travel over a retained part remain unverified.

The network view matched the 2.1.3 Moonraker `machine.py` and
`proc_stats.py` handlers on 32 synthetic wired and wireless snapshots
and 32 sets of interface counters. Tests cover opt-in filtering, traffic
rates, counter resets, HTTP, JSON-RPC and live statistics. An isolated
Python 3.7 container supplied real loopback counters. No printer network
interfaces or Wi-Fi credentials were used.

A paired screen replay in packaged Klippy changed the active SD speed
from 100% to 50% and back before dashboard tuning and object exclusion.
Runout replays ignored the same Quiet press while paused.
The Controls replay homed cold, moved X by 1 mm, set three heater
targets, extruded 10 mm with a simulated hot external spool and verified
that motor release after cooling cleared all homed axes. Separate socket
and session tests cover selection lifetime, changed targets, missing
acknowledgements, immediate Off and rejection of stale motion samples.
Fan page tests cover three switches, numeric sliders, a change during
a drag and late releases after switching pages.

In the stock Fluidd **System** view, Chromium displayed the selected
Ethernet fixture and omitted an unselected Wi-Fi interface. Both
[log downloads](handover/SLICER.md#system-log-downloads) used a fresh
ticket and a date parameter. The downloads contained separate filtered
state logs for Klippy and the bridge.

In Chromium the notification bell in the original 2.1.3 Fluidd build
listed a simulated Box fault. **Clear all** sent
`server.announcements.dismiss` with the incident ID and the panel showed
**No notifications** while the controller fixture remained in fault.
Separate session tests cover interrupted prints, history storage faults,
reminders and replacement incidents.

[Panel fault messages](handover/README.md#panel-fault-messages) cover
idle preparation and Box failures on page 44 and cancelled jobs on
page 45. Synthetic terminal SD errors on print status, the keypad and
the cancel dialog discard the previous gesture and its delayed release.
File-output scenarios check a stuck spool, an interrupted mesh,
lost filament and a stalled purge. Returning Home leaves the Box fault
latched. An authenticated loopback WebSocket identifying as QIDIStudio
received a mesh failure, a second failure at the same step, a panel
disconnect and both clear events from the regular status monitor.
Client replays also cover matching step and lane labels. The display artwork, error screen
during controller shutdown and vendor error catalogue remain unverified.

A loopback HTTPS receiver checked the six device report fields. With
a live local TLS Mosquitto session, a verified HTTP error containing
integer code `40004` stopped broker access, retained the private profile
and blocked its reuse. Local printer status remained available. The
test advanced a synthetic timer and supplied an interface fixture.
It exercised neither the vendor cloud nor P2P.

A local TLS test sent a wrapped `focus.start` request with the 2.1.3
`objects.objects` selection. The bound user received the simulated
`print_stats.state` without the private filename. Session tests cover
renewal, full refresh and rejection of mixed RPC and focus messages.

Touchscreen replays covered page 29 export, pages 51 and 52, a lost
reply, a stale request, a changed panel, a missing mount, a redirected
output directory and a write failure. A separate Python 3.7 container
wrote and read the report on an isolated tmpfs mount. Physical media,
the panel artwork and error-page access remain unverified.

[Page 106 replays](handover/SLICER.md#panel-network-diagnostics) separated
router and server timing, gateway failure and certificate rejection.
Leaving or changing address during the first measurement suppressed
the second. Physical gateway timing and the panel layout remain unverified.

[Panel local account](handover/SLICER.md#panel-local-accounts) replays
covered pages 88–93, six-row pagination, creation, matching password
entries, session revocation, deletion and stale confirmations. One test
deleted and recreated the selected name through the API before the
confirmation reached the bridge. The replacement account survived.
The packaged `panel-accounts` replay registered a user through the
private panel socket and logged in after reopening the bridge.
Physical navigation, text clipping and keyboard behaviour remain unverified.

Page 62 replays switched from a synthetic wireless address to a wired
address, removed the wired link, checked the cleared value and returned
Home. The default view omits MAC addresses, network names and account
labels. With pairing enabled a linked nickname appears on Network and
Account. The Wi-Fi option can display the connected network name.
Settings tests followed a delayed release into page 32, checked the
base version and disabled update actions, opened pages 31 and 21 and
returned to Network, Controls and Files. A separate replay switched
between System and Update and exercised an outstanding export.
The separate `panel-updates` replay followed pages 32 and 66 through
the private socket and checked Klippy's reservation during a simulated
system install, release afterwards and the updated version on screen.
Tests refused an immediate second tap, changed inventory, disconnected
panel, active job, hot printer and mismatched installed version. An
uncertain systemd timeout kept the reservation. The stock online update
service and the physical display remain unverified.
Physical rendering, resource-local actions and tab timing still need
bench checks.

[More settings and material notices](handover/SLICER.md#more-settings-and-material-notices)
cover page 33, shared client sound preferences, file pictures and the
two material groups. A local subscription replay checked that the stock
`beep_off` command and a panel press both updated `output_pin sound.value`.
The packaged replay dismissed a PETG notice and checked the
scheduled beeper edges on completion and cancellation. It rejected
stale, mismatched and duplicate signals. Physical sound and panel timing
still need testing. The startup wizard and factory restore are unavailable.

The [sleep and wake replay](handover/README.md#panel-sleep-and-wake)
suspended the ABS notice, simulated runout and removed the USB source.
The panel woke to the paused job without issuing a resume. Separate
tests covered a completed print, stale Box selections, keypad and fan
edits, levelling progress and a sleep notification racing a page query.
Loopback tests cancelled a pending Link code and a network measurement.
The display's sleep timer and physical UART timing remain unverified.

The print notifier matched 216 transitions from the 2.1.3
`job_state.py` handler with the `notifier.py` standby exclusion.
The comparison varied old and new states, filename and elapsed time.
A separate loopback HTTPS test exercised two transitions and rejected
a redirect. This covers one JSON notification format. Delivery through
QIDI's mobile application and other Apprise transports remains untested.

## Verification boundaries

Run `python -m pytest -q unofficial/tests` for synthetic coverage and follow
the [handover tests](handover/README.md) for packaged Klippy replays.
The [hardware checklist](HARDWARE.md) separates simulated evidence from
measurements needed on a dedicated bench. Keep personal job files, device
identifiers, credentials and calibration data outside the repository.

Stock client compatibility requires testing the released applications.
Stock service compatibility additionally requires authorised device and
account provisioning and observation of the service accepting each
operation. A local API response cannot prove cloud delivery. The handover
keeps the stock cloud processes stopped and the independent code does
not copy their credentials or distribute vendor binaries.
