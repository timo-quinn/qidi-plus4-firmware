# Supervised Plus4 service handover

For the consolidated alpha.18 release, start with [the hlab installation guide](../INSTALL.md).

The supervisor bundled in the alpha.18 ARM64 host ZIP exercises a
temporary switch from the stock service stack to diagnostic Klippy.
The [file-only trial](../REMOTE.md) remains the first test. Handover
disconnects the stock screen client, API and Klippy and opens the real
mainboard, toolhead and, when configured, Box transports. The optional
[commissioned printing mode](#commissioned-single-spool-printing)
uses a separate approval path. The diagnostic configuration
omits printing and heater controls. The diagnostic process has a private input
pipe without a G-code producer and no API socket. It does not flash the
controllers, install a panel resource or change service enablement.

**Keep it on an isolated bench.** Connecting Klippy can change controller
state, including pin configuration and resets. Host recovery cannot
guarantee controller recovery. Boot, power loss, physical safety,
serial timing and controller compatibility still need attended tests.
Have a separate local recovery path. Do not queue work or allow other
clients to start jobs or manage services during the test.

## Assemble offline

From the source root on Linux, use an independently verified alpha.18
host ZIP and a new output path. Use the ZIP digest, not a package digest.

```sh
python3 -m unofficial.handover.provision \
  --bundle "$HOST_ZIP" --sha256 "$TRUSTED_SHA256" \
  --out artifacts/bench/plus4-handover
```

This only creates files. It checks archive members, the digest and the
bundled receiver, retains the ZIP and adds the readiness extra to the
extracted tree. The ZIP covers the units and supervisor. The separate commissioning
manifest has its own digest.

For manual installation without hlab, provision the complete tree under
`/usr/local/lib/plus4-handover` as root, keeping modes and timestamps,
with no links or group or other write access. The system manager must
load the supplied static `plus4-handover.service` from
`/etc/systemd/system/` without overrides. Reload after placement and
leave the unit disabled. Keep this tree independent of the user-writable
trial. The hlab installer automates placement using existing administrator access.
Grant only the fixed coordinator actions below to a trusted operator.
Never grant general Python, shell or systemctl privileges for this test.

## Operating contract

The target must be a saved stock ARM64 Plus4 on SOC 2.1.3, with stock
Klippy running as `mks`, local Moonraker on 7125, the expected UART pair
and, by default, one retained 1.1.1 Box. For a machine with only the
two printer controllers, see [Printing without a Box](#printing-without-a-box).
The host needs Python 3.7 or later, systemd
with notification, watchdog and invocation ID support and an SSH account
with noninteractive access to the reviewed coordinator. `hlab` calls
`sudo -n /usr/bin/python3 -I -B /usr/local/lib/plus4-handover/control.py`
with `handover` and the lowercase digest, `handover-status` or `restore`.
The unit alone runs the internal prepare and recovery hooks.

```sh
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial handover bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial restore bench16 --yes
```

1. Require stock Klipper and Moonraker, a ready idle printer, no active
   or paused job and every heater off with a reading above 0 and below
   45 °C. Verify device identities and exclusive ownership by stock Klippy.
2. Record the initially active services and systemd invocation under
   `/run/plus4-recovery` before interruption. Install temporary systemd
   conditions to block stock restarts. Stop active `QIDILink-client`
   and `makerbase-client` services, then Moonraker. Check idle again
   through the stock Klippy [API socket](https://www.klipper3d.org/API_Server.html)
   before stopping Klipper. Require all ports free.
   If systemd reports QIDILink as masked, inactive and dead with no main
   process, the supervisor leaves the mask in place. It skips the temporary
   guard for that service and excludes it from the stop and restart lists,
   including during boot recovery. A masked screen or core service still
   blocks handover.
3. Run packaged Klippy as `mks`. Require matching controller reports
   and an active reactor for readiness. The coordinator checks that
   the same main process owns every configured controller port before confirming
   `diagnostics`. Allow 90 seconds for startup including preparation,
   then 120 seconds of runtime with a 15-second watchdog.
4. On startup failure, shutdown, watchdog expiry, runtime expiry or
   explicit stop, [systemd](https://manpages.debian.org/buster/systemd/systemd.service.5.en.html)
   runs `ExecStopPost` locally. Loss of SSH leaves this deadline in place.
   Release the guards and start missing members of the recorded set in
   reverse stop order. Verify the set, health and controller ownership
   before clearing the recovery record. Stock startup scripts may have
   side effects such as time synchronization and filesystem resize tasks.

A failed command leaves the result uncertain. Inspect `handover-status`
and `journalctl -u plus4-handover.service`. Keep the runtime record and
guards intact. `restore` can retry incomplete recovery even if Moonraker
is down. The recovery hook has a 165-second budget within the systemd
stop timeout. Within that budget the supervisor allows up to 120 seconds
for stock Klipper to reset the controllers and reconnect. It still requires
a cold idle printer, exclusive controller ownership and the original service
set before promotion. Print recovery also allows up to 120 seconds for
the direct Klippy check before starting clients. Both waits share the
165-second hard limit. A controller latched in shutdown still requires
inspection and manual recovery. If the host cannot prove recovery, stop testing and use
local recovery. Runtime records and guards disappear on reboot.
A `stock` result verifies host services and controller ownership at the
time of the check. Confirm the screen, Box and printer separately.

After a live `restore`, including the one inside `permanent`, the coordinator
keeps the control lock while it checks the restarted services. This step
has its own 60-second window outside the recovery hook. Stock Klipper can
report `idle_timeout=Printing` shortly after its first ready response.
Only a ready printer in standby with no active SD job or pause, cold
heaters and zero targets qualifies for another poll. The coordinator
checks service membership and port ownership on each pass. Transient
activity resets the count. Three consecutive full idle checks spaced
three seconds apart are required before returning to the caller.
Failed final checks discard the timed trial's promotion proof without
repeating the handover. An ordinary status query never waits for startup.

## Persistent diagnostic activation

Persistent mode keeps the same diagnostic configuration, private input,
controller checks, startup deadline and watchdog. It removes the two-minute
runtime limit for the resident unit. Stock Moonraker, the display client and
printing remain unavailable while the resident unit owns the controllers.
This is a supervised development mode. It cannot operate the printer for
daily use. Keep an independent local way to recover the host and controllers.

### Administrator prerequisites

The offline output includes `resident.py`, two additional service units
and the initramfs scripts. The companion must be provisioned as a
consistent set. Replacing only the Python files on an older bench is
unsupported.

- Keep stock services enabled and keep `plus4-resident.service` static.
  Put both extra unit files unchanged under `/etc/systemd/system/`. Only
  `plus4-boot.service` needs enabling for recovery at multi-user boot.
  Neither operation changes the installed stock units or bootloader.
- Provide a real, root-owned mode 0700 directory at
  `/var/lib/plus4-handover` on the persistent journaled ext4 root device.
  The parent and directory must already be durable. Overlays, separate
  state volumes and volatile filesystems are outside this setup.
- The resident unit creates `/var/lib/plus4-box` as a private mode 0700
  systemd state directory for the print service user. This directory
  holds the [automatic reload preference](#automatic-spare-lanes) and
  [recent SD print records](SLICER.md#print-history) for each commission.
  With `--power-loss` it also holds a private copy of the active
  SD job and its latest eligible [checkpoint](#interrupted-external-spool-jobs).
  Keep the root recovery directory and the commission read-only to this user.
- A reviewed initramfs-tools image needs `initramfs-hook.sh` as an executable
  build hook at `hooks/plus4-tools` and two scripts in
  `scripts/local-premount/` under `/etc/initramfs-tools/`. Install
  `premount.sh` as `plus4-proof` and `root-uuid.sh` as `plus4-root-uuid`.
  Keep all three root-owned and executable. On Armbian a UUID may still
  be unresolved here. The second script uses initramfs-tools to wait for
  udev and resolve the UUID for the same check, leaving the mount target
  unchanged. The image must preserve `/run` across
  root switch and run the check **before** filesystem repair, journal
  replay or mount. Only an explicit --prepare-boot regenerates the current initramfs.
  Verify the boot path on a spare host before enabling promotion.
- The [pre-mount step](https://manpages.debian.org/bookworm/initramfs-tools-core/initramfs-tools.7.en.html)
  uses `dumpe2fs` to reject a missing journal, unclean filesystem or
  [pending recovery](https://www.kernel.org/doc/html/latest/filesystems/ext4/super.html).
  It writes a root-only witness binding the kernel boot ID to the device.
  The coordinator checks both against the current boot and state directory.
  Missing evidence prevents automatic resume and new promotion.
- Permit the same fixed administrator entry point with `promote` and
  the trusted ZIP digest. Never delegate internal boot or unit hooks.

### Operator sequence

On an isolated, attended bench complete a timed handover and explicitly
restore it before its deadline. A successful trial and verified stock
restoration qualify one promotion on this boot for the same digest,
controller configuration and service set. A file-only test cannot qualify promotion.

```sh
hlab printer firmware unofficial handover bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial restore bench16 --yes
hlab printer firmware unofficial promote bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial handover-status bench16
hlab printer firmware unofficial restore bench16 --yes
```

A `resident` receipt requires systemd readiness and exclusive controller
ownership. Explicit restore persists revocation before stopping the
candidate. The same restore command also retries failed recovery. A
missing receipt means the state is unknown. Reconnect and inspect status
before doing anything else.

### Recovery after interruption

Before any resident takeover, the coordinator writes the active stock set,
Box path (or `none`), archive digest, kernel boot ID and service invocation to
`/var/lib/plus4-handover/intent.json`. It flushes the file, replaces it
atomically and flushes the directory. An interruption in `starting`,
`running` or `recovering` selects stock at the next boot. A successful
service exit during an orderly manager shutdown can mark `clean`.
The next boot consumes this permission before verifying stock recovery.
Only `clean` plus the independent pre-mount witness allows a single new
attempt. The host rechecks the archive, controller and idle guards.
An interrupted recovery or failed start never requests another attempt.

Inspect `journalctl -u plus4-boot -u plus4-resident -u plus4-handover`
and preserve both the persistent record and runtime evidence if stock
cannot be confirmed. Corruption, damaged storage, a missing recovery
unit, a controller that needs reset or power loss during a physical
operation can require local intervention. The mechanism assumes storage
honours flushes. It cannot repair an unbootable host.

## Commissioned single-spool printing

`promote-print` is an experimental, separate opt-in to the packaged
Klipper operations stack. Plain `promote` always selects diagnostics.
By default the print service takes over all three controller links,
reads the Box inputs and expects a single externally loaded spool.
An optional [accessory profile](#box-and-panel-options) adds single-lane
runout supervision and a local touchscreen session. Moonraker and QIDI
cloud services remain offline. A separate [calibrated cold load](#calibrated-cold-load)
can advance one selected lane up to the inlet switch on an attended bench.
The opt-in [multicolour profile](#supervised-multicolour-printing) adds
cutter travel, lane exchange, purge, wiping and resume for mapped tools.
Its supervised mode requires two operator checks per change. The separate
[automatic mode](#automatic-multicolour-printing) uses bounded travel,
switch order and encoder feedback from initial loading through resume.
Physical feeding, cutting and extruder engagement remain unverified.

**Bench verification required.** This code has only been exercised with
simulated hardware. Independently verify the board, probe, Z reference,
travel, heater sensors, PID calibration, cooling and shutdown behaviour.
Follow the [profile checks](../printer/README.md#review-the-commissioning-profile)
and [Klipper commissioning checks](https://www.klipper3d.org/Config_checks.html).
Keep independent stop and recovery access. A successful diagnostics
trial cannot certify a print profile or prove that an MCU will accept it.

### Printing without a Box

Use `--no-box` when assembling the companion for a stock system configured
with **only** the two printer UART controllers. Use the option for the
initial diagnostic assembly too. In the commissioned example below replace
`--box "$BOX_DEVICE"` with `--no-box`. You can still include `--panel 2.1.3`.
The external spool must already be loaded for printing. Lane, sensor,
reader, drive and multicolour options for a Box are incompatible.

Keep the generated `uart-only` file with the root-owned installation.
The coordinator checks the stock MCU list, firmware identities, UART
paths and baud rates, heater readings and exclusive port ownership. A
reported Box or a QIDI Box entry in `/dev/serial/by-id` prevents takeover.
The manifest, restored trial and recovery record bind this mode to `none`.
Do not switch profiles or attach hardware during handover or recovery.
A missing Box on a normally provisioned host still fails preflight.

This option belongs to the companion. The separate alpha.18 file-only
trial still requires a Box. It cannot validate this installation. The
packaged tests use synthetic devices. The two-controller handover still
needs attended verification on a suitable bench.

### Prepare the print service offline

Use the same administrator prerequisites as persistent diagnostics,
including stock-first boot and independent filesystem checks. Supply a
verified, locally rendered commission directory with measured PID values
for every enabled heater. A Beacon profile requires its calibrated
default model. Use the intended host's machine ID and exact retained
Box path. Keep this data, its output and job files out of Git.

```sh
python3 -m unofficial.handover.provision \
  --bundle "$HOST_ZIP" --sha256 "$TRUSTED_SHA256" \
  --commissioned-profile "$COMMISSION_DIR" --machine-id "$MACHINE_ID" \
  --box "$BOX_DEVICE" --out artifacts/bench/print-host
```

The output reports `profile_sha256` for `commission.json`. It binds
the verified settings, host ZIP, machine ID and Box path or `none`. Independently
review the manifest and companion code before provisioning. A digest
identifies those settings and does not establish their accuracy. Keep
the installed manifest root-owned and readable by the local service.
Install the matching service unit with its quiesce hook as a set.
Allow the fixed coordinator operation `promote-print` with exactly the
two lowercase SHA-256 values. No new script path is supplied over SSH.

On an attended, independently commissioned bench, qualify one activation
through a timed handover followed by explicit verified restoration.

```sh
hlab printer firmware unofficial handover bench16 --sha256 "$TRUSTED_SHA256" --yes
hlab printer firmware unofficial restore bench16 --yes
hlab printer firmware unofficial promote-print bench16 --sha256 "$TRUSTED_SHA256" --profile-sha256 "$PROFILE_SHA256" --yes
hlab printer firmware unofficial handover-status bench16
```

A `print-service` receipt confirms service ownership. Activation does
not select or start a job. At every start, the service regenerates the
configuration, checks the operations profile and any passive Box profile, and uses
a fresh virtual SD directory under `/run/plus4-diagnostics`.

### Box and panel options

The offline provisioner accepts the following optional flags
with a commissioned print profile. Each changes `profile_sha256`. Review
the new digest before any promotion. Plain diagnostics ignore these
features. Older profiles keep their original behaviour.

* `--box-environment` enables the Box 1 AHT2X temperature and humidity
  sensor on I²C3 (address 56) and the two MGB18 temperature inputs on PC1
  and PC2. It does not enable heater, fan or drive outputs. Verify that the
  retained controller supports the bus and pin mapping on a dedicated bench
  before commissioning. The [client fields](SLICER.md#box-status-and-material-labels)
  are for observation only. A failed AHT2X read can stop sampling until
  Klippy restarts.
* `--box-air-test` enables the [cold fan checks](#retained-box-fan-checks).
  It requires `--box-environment` and excludes `--box-slot` and all Box drives.
* `--box-reader-map` enables [stationary RFID reads](SLICER.md#read-a-stationary-spool)
  on a retained Box with `--box-slot`. Supply four digits in physical
  lane order A through D. Each digit selects reader 1 (SPI2 PC6) or 2
  (SPI2 PC7). Each reader must serve exactly two lanes. For example,
  `1212` would pair A with C and B with D. This is a synthetic fixture,
  **not a verified wiring map**. Establish antenna coverage and isolation
  on a bench first. Omit the flag if either is unknown. The independent
  host uses its packaged retained-controller protocol adapter. A missing
  FM17550 command or incompatible controller can prevent startup. This
  option does not enable the independent MCU diagnostics or any drive.
* `--box-auto-tags` with `--box-reader-map` permits separate
  [stationary reads on startup and insertion](SLICER.md#automatic-stationary-reads).
  Both switches start off. Enable them only for authorised spools with
  verified antenna isolation. After enabling a switch, the printer can
  read tags with the bridge closed. These switches never feed filament.
* `--box-slot slot0` selects lane A on the retained Box. Slots 1 through 3
  select B through D. The independent host uses the existing polled inputs
  and [runout guard](../box/README.md#supervised-runout-pause). This flag
  alone adds no driver pins. Verify switch polarity and path identity on an isolated
  bench. A physical load needs operator confirmation at every startup.
  A lane or path change, filament loss or monitoring gap can latch the
  guard. Check that a pause actually occurred. Heater targets may remain
  active. Encoder readings here are observations only.
* `--panel 2.1.3` requires a separately verified GLOBAL panel resource
  and service-user access to `/dev/ttyS1`. The host version cannot identify
  the panel. The coordinator checks for other owners after stock stops,
  then verifies the candidate PID owns all four ports. The display worker
  uses exclusive serial access at 115200 baud and the private Klippy socket.
  A valid page refresh is required before readiness. Initial faults or
  timeouts trigger stock recovery. A later protocol failure closes the
  session and reports `panel: fault` in `plus4_handover`. The print can
  continue. Keep independent controls available. A busy UART prevents
  a stock display restart until the conflict is resolved and recovery retried.

Some GLOBAL 2.1.3 panels omit the touch edge. The paired worker accepts
a single such tap for Home to Files or Control and their returns to Home.
On Files, two through eight identical short Home taps in one poll count
as a single return to Home. Other short bursts, mixed taps and short
file selections are discarded. The Home button can also leave Files after
a slow row refresh or alongside an exact Files page reply. The host still
checks the panel and job identity, the current page and the destination.
A short touch racing a matching Home or Control page
reply requires another tap. No edge-less tap authorizes a printer command.
When the Files page sends six row notifications on
entry, the host verifies each changed row property by reading it back.
A partial sequence or a different property value interrupts the session.
After confirming Files and rendering the list, the host sends `tsw 255,1`
once per entry to enable touch on that page. This also applies to an empty
library and to the return from a preview. Optional thumbnails can arrive
later. Ordinary refreshes do not repeat the command.

The [paired controls](../screen/README.md#paired-controls-on-213) include
pause and a separate cancellation dialog. Initialization requires a panel
ready event while idle. The base controls cannot confirm a loaded spool,
move filament or select a new file. The separate
[manual panel option](SLICER.md#manual-controls-on-the-213-panel)
adds attended heating, cold homing, jogging, external-spool extrusion
and motor release. Always check the selected distance and heater targets.

During a verified SD print the Quiet button on page 17 requests 50%
speed. Wait for the highlighted icon and the new speed before pressing
again. A second press in Quiet mode requests 100%, even if the job was
running at a different percentage before the first press. Only a Quiet
request for the same job can enable this return to full speed. Selecting
50% manually does not enable it. A different observed speed clears Quiet.
Both actions require matching consecutive panel samples and an active
print. Pauses, heater waits, Box faults, tool changes and stale requests
prevent switching. No fan, driver or Z setting changes with this button.

### Panel fault messages

On a connected 2.1.3 panel, return to Home and wait for one quiet refresh.
If Klipper is ready and idle, the companion shows a stopped Box operation
or interrupted preparation on page 44, or page 45 after a cancelled or
failed print. A terminal SD error can also open page 45 directly from
print status, the print keypad or the cancel dialog. A touch arriving
with the error does not act on the job or acknowledge the message.
The message identifies the step and, when known, the Box lane numbered
1 through 4. A stopped step can also mean an operator cancelled it.
For more detail inspect the local controller status.

Press the return button to dismiss the current notice. Dismissal never
clears the controller fault or retries a command. A new failure can
appear even at the same step. If the cause clears, the screen returns
to Home automatically. A new verified job takes priority. A sleeping
panel shows an outstanding notice again after waking and refreshing
Home. No bridge is required. [Desktop and web alerts](SLICER.md#printer-announcements)
have separate dismissal state.

The 2.1.3 xindi export uses field `t0` on pages 44 and 45 and widget 0
for Home (`decompiled.c` lines 33890–33917 and 159131–159136).
The independent controller handles stopping the operation. The display
uses fixed local labels and sends no cancellation command. A Klipper
shutdown ends the panel session and triggers the existing supervisor
recovery path. It cannot be acknowledged on page 30.

### Panel sleep and wake

The paired 2.1.3 companion listens for the panel's sleep and wake
notifications. The panel controls when it sleeps. Changing the stored
`general.sleep_time` preference does not program a timer on the display.

Sleep suspends panel queries and writes. A selection, unfinished edit,
cancel confirmation or gesture received with a sleep or wake notification
is discarded. This includes pending Box lane selections and fan slider
edits. Sleep also requests cancellation of an open Link pairing session
or network measurement. It leaves an existing account binding intact.

On wake, wait for the refreshed page before pressing a control. The
companion checks the panel identity and current job. A verified print
or pause opens print status. A finished job returns to Home. An interrupted
heater keypad can return to Controls if manual access is still available.
An already submitted bed mesh keeps its progress screen so the operator
can still stop that operation. Sleeping never pauses or resumes a print.

A panel restart uses the existing idle-only startup checks. An unexpected
page, an ambiguous navigation reply or malformed traffic can still stop
the panel session. Keep independent controls available. The
[offline replays](../tests/test_panel_files.py) exercise complete
notifications, including a sleep signal in place of or next to the
expected page reply. Serial timing and rendering need a physical bench.

### Retained Box fan checks

**Bench use only.** The retained V1.1.1 controller can run a one-second
pulse on a single output. Check board identity, wiring and safe clearance
first. Leave the printer idle with no file selected, all heaters cold and
off, all four Box lanes empty and the shared path clear. The Box inputs
must be stable for two seconds. The air and both probe readings must be
above 0 and below 35 °C. A difference over 8 °C between the two probes
blocks a test.

Run one [operator command](#local-operator-controls) at a time with
`--yes`. Use `box-fan-a` for PA4, `box-fan-b` for PA5 and `box-fan-board`
for PA6. The controller queues both edges and configures a two-second
MCU output limit, with low startup and shutdown values. Wait for
`plus4_handover.box_environment.cooldown` to clear before another test.
The `last_fan` field identifies the last request. Neither that field nor
the command reply establishes that a fan spun. Confirm direction, airflow
and stop in person. No network or touchscreen command starts the test.

The `box-air` packaged rehearsal decodes all three pulses and checks for
the absence of PA3 configuration and Box motor steps. It interrupts the
two simulated ADC streams and checks refusal of a fourth pulse. There is
no physical airflow measurement. The Box heater remains unassigned.

### Print keypad

On a verified active print, select **Flow** for 90–100% or **Speed** for
50–100%. Enter one value on the keypad and check the updated percentage
on the printing page. Changing speed here clears Quiet mode, even at
50%. A flow change leaves Quiet mode alone. Allow two seconds between
commands. The keypad also supports Pause and the separate cancellation
dialog. Returning without a value leaves both factors unchanged.

The paired service confirms page 17, opens page 18, and expects a single
page 17 setting for the selected widget. It checks the job, both factors
and the interlocks during the edit. It abandons the edit on sleep,
a missed refresh, a conflicting change or a 30-second timeout. The
printer rechecks the selected factor under the G-code lock before
issuing `M220` or `M221`. The 2.1.3 `xindi` handlers at lines
157827–157875 and 162574–162591 identify the page and widget mapping.
The independent service keeps its existing ranges and rejects values
outside them. The `dashboard-tune` replay checks both settings against
a packaged SD job. Physical keypad timing remains untested.

### Paired resume

To resume an ordinary supervised pause,
first check the printer and clearances and re-arm the lane if needed.
Use `permit-resume --yes` once. This authorizes the paired panel for
15 seconds without moving the printer. Wait for a fresh printing-page
refresh and press pause/resume once. The permission applies to that pause,
job, open file and position. Klipper still checks the selected file, axes,
hotend and filament before restoring coordinates. A lost response may
mean the action took effect. Check status before retrying.

- For an external spool, the enabled inlet switch must detect filament.
  If a Box is configured, its monitor must be online and report a clear path. A reported
  inlet transition, shared path transition or encoder edge invalidates
  the permission even if the final reading is unchanged. These checks
  cannot identify the material or prove that the nozzle is clear.
- For a Box lane, the same lane must remain armed without a latched fault.
  Re-arming invalidates an existing permission.
- The paired panel needs the same permission across two consecutive
  printing-page confirmations. A touch received before the first refresh
  cannot use a new permission. Resume consumes it before invoking the
  macro. Manual M600 changes still require `resume-filament`.

### Status reporting

[MQTT reporting](REPORTING.md) includes a standalone read-only TLS client
for a separately provisioned broker. The slicer bridge can run the same
reporter with optional [remote job controls](REPORTING.md#broker-job-requests).
Provisioning the companion leaves both reporting and controls disabled.

### Slicer connections

The optional [slicer bridge](SLICER.md) provides a loopback API for
trusted job uploads, an optional persistent library with previews, queue,
history, live WebSocket status, an optional [local dashboard](SLICER.md#local-dashboard),
[camera access](SLICER.md#live-camera),
[layer and timed recordings](SLICER.md#timelapse-recording),
[panel file browsing and opt-in starts](SLICER.md#browse-on-the-213-panel),
[remote starts from a trusted HTTPS origin](SLICER.md#remote-start)
and [opt-in manual controls](SLICER.md#manual-controls) in commissioned mode.
The operator starts it separately. It never changes the resident unit's
Unix-only socket restriction. Keep the stock network services stopped.

### Local operator controls

Run `python3 -I -B /usr/local/lib/plus4-handover/printctl.py status` as
the print service user on the bench. Substitute a control below for
`status` and add `--yes` for commands that change the printer. The private
[Klipper API](https://www.klipper3d.org/API_Server.html) socket and PTY
are trusted operator interfaces. Do not expose them over a network.
They accept raw Klipper commands beyond this helper's checks.

| Command | Purpose |
| --- | --- |
| `prepare` | Run the [attended cold preparation](#attended-cold-preparation) cycle using the commissioned stock probe. |
| `abort-prepare` | Request a stop at a probe sample or command boundary from a second local session. |
| `home`, `tram`, `home-z`, `mesh` | Separate attended preparation steps. Verify each result before continuing. |
| `box-fan-a`, `box-fan-b`, `box-fan-board` | Request one [cold fan pulse](#retained-box-fan-checks) on an empty Box. |
| `trace-load` | Record manual loading as JSONL, without arming or moving anything. |
| `feed` | Begin a calibrated, cold feed to the inlet. Keep this client connected. |
| `abort-feed` | Request a stop between increments from a second local session. |
| `reset-feed` | After inspection and manual clearance, release the one-shot feed latch. |
| `confirm-loaded` | After manually checking the configured lane, path and inlet, arm the guard with two seconds of stable evidence. Repeat after clearing a runout. |
| `disarm` | Clear supervision while idle after cancellation or completion. |
| `prepare-start --job FILE` | Check one external-spool job, run attended cold preparation and start the selected job automatically after a successful mesh. |
| `prepare-auto --job FILE` | Run [attended Box preparation and start](#attended-box-preparation-and-start) with a separately measured approach to the service station. |
| `start --job FILE` | Copy a trusted job to temporary storage and request native SD preflight. |
| `start-colour --job FILE` | Request SD preflight and enable supervised changes for this job only. |
| `start-auto --job FILE` | Start a commissioned automatic job from a clear path. Keep the client connected through the initial feed. |
| `transfer` | Confirm a clean cut and authorize withdrawal, parking and replacement feed. |
| `purge` | Confirm extruder grip and authorize purge, wipe and automatic resume. |
| `abort-change` | Interrupt a pending change from a second local session. |
| `reset-colour` | After inspection and clearance, clear the current colour fault while cold and idle. Leaves the job stopped. |
| `pause`, `resume` | Pause or resume a supervised job. |
| `power-loss-status` | Inspect the checkpoint when commissioned with `--power-loss`. Read only. |
| `power-loss-resume --checkpoint TOKEN` | Release one [attended continuation](#interrupted-external-spool-jobs) after inspection. |
| `power-loss-permit --checkpoint TOKEN` | After the same inspection, wait for [one paired panel confirmation](#interrupted-prints-on-the-213-panel). |
| `permit-resume` | Allow one paired touchscreen resume for an ordinary pause with a verified external feed or armed Box lane. |
| `resume-filament` | Confirm a completed manual M600 change and request resume. |
| `cancel`, `cooldown` | Request cancellation or the profile stop macro. Verify targets and actual temperatures. |

A job needs a homed, trammed machine, a nonempty mesh, a first command
of `PRINT_START` with the required targets, and a final `PRINT_END` or
`END_PRINT`. Follow the [job requirements](../printer/README.md#native-virtual-sd-preflight).
Use only reviewed G-code. Preflight is not a sandbox. Keep the original
file outside the runtime directory. An accepted command is not evidence
of print completion. Check status after every transition.

### Interrupted external spool jobs

**Simulation only.** The resident print profile accepts `--power-loss`
during provisioning for an external spool, a confirmed single lane or
[automatic colours with measured travel](#interrupted-automatic-box-jobs). This
changes the commissioning digest. It never starts heating or moving on
boot. Service rollback remains independent of job recovery.

The writer copies the open SD selection into private persistent storage
(up to 256 MiB with another 32 MiB free) and checksums the whole source.
It coalesces progress records and waits for the estimated MCU clock to
pass each motion boundary. Supported markers are `SET_PRINT_STATS_INFO
CURRENT_LAYER=n` after the first layer with a known total, or `M73 P1`
through `M73 P99` with optional integer `R`. A job without usable markers
has no recovery point. Storage errors leave printing available. Allow
space for temporary copies during recovery, including two copies of
the remaining G-code under the runtime directory. An interruption can
leave private working files on disk. Treat them as sensitive.

1. As the service user inspect `printctl.py power-loss-status`. Check
   the interrupted source name, SHA-256, byte position, layer or percent,
   XYZ, E and targets against the actual part and approved original.
   `tracking` reports the last durable byte offset during printing.
   `available` means the private record matches the latest interrupted
   run. Source verification and live checks still have to pass.
2. **Abandon the job if there is any uncertainty.** Motion may have
   continued past the saved point or slipped. Check adhesion, nozzle
   clearance over the entire part, extrusion state, material and
   the exact restart boundary. Never run automatic homing, tramming
   or bed probing over a part. Proceed only on a qualified fixture
   where the original coordinate system, tramming and identical mesh
   can be established safely. The stationary, cold, homed machine
   with an external spool or confirmed lane must have filament at the inlet, at least
   5 mm above the saved Z and a clear XY route. For automatic colours
   use the station and empty-path checks below instead.
   This check cannot detect taller obstacles or a moved part.
   For a single commissioned lane check `record.lane`, the actual spool,
   the loaded path and inlet. Use `printctl.py confirm-loaded --yes`
   after the inputs have been stable for at least two seconds. The
   controller checks the armed lane and live switch counters twice.
   No single-lane feed is requested during recovery.
3. Only after verification, use `printctl.py power-loss-resume
   --checkpoint TOKEN --yes` with the full `record.checkpoint` value.
   This consumes the record before submitting the continuation to native
   SD preflight. A lost response or failed submission requires inspection.
   Never retry a start on the assumption it failed.

The continuation uses one `PRINT_START`, moves across at the established
clearance, descends to the checkpoint, restores the three fan requests,
acceleration, feed, speed, flow, extrusion origin and modes, then runs
the remaining bytes. It retains the latest supported `M73` report and
rebuilds QIDIStudio object definitions and the active part. Excluding
a part retires the earlier checkpoint for that job. Duplicate names
or ambiguous part boundaries prevent recovery. Unsupported prefixes
such as custom macros and coordinate transforms fail closed.
Active object exclusions and nested recoveries are unsupported. Completion and cancellation retire the checkpoint asynchronously.
A sudden power cut can lose pending records, including a terminal event.

The packaged replay kills Klippy, removes both runtime copies, starts a
fresh instance with synthetic preparation, rejects a stale request and
checks restored fan commands, position, part selection, incremental
extrusion and final heater targets. A second replay checks that a part
exclusion leaves no resumable selection after the restart. This exercises process loss. Power failure on real media,
motor position, heat, adhesion and safe physical access remain unverified.

### Interrupted prints on the 2.1.3 panel

**Simulation only.** With both power-loss recovery and a paired 2.1.3
panel commissioned, an available checkpoint opens the interruption
dialog on the next quiet Home refresh. No motion or heating starts on
boot. The stock display handler selects page 56 on interruption and
maps controls 0 and 1 to resume and clear. Control 2 clears a display
flag and supplies no permission to start or discard.

* **Resume** without a release returns Home and keeps the checkpoint.
  Complete the [inspection and preparation](#interrupted-external-spool-jobs),
  including the [Box checks](#interrupted-automatic-box-jobs) if applicable.
  To require a touch for the final step, run
  `printctl.py power-loss-permit --checkpoint TOKEN --yes` as the service
  user. Keep the command running. It verifies and stages the continuation,
  checks the live machine and waits up to 30 seconds for a fresh press on
  the newly offered dialog. A touch on an earlier dialog cannot approve it.
  Confirm only if the route and part remain safe. Check the command result
  and actual printer state before any further action.
* **Clear** requests permanent discard of the recovery copy on a cold,
  idle printer. This also cancels a pending release. The writer retires
  the checkpoint and private source asynchronously. Verify
  `power-loss-status` and check for storage errors. An immediate loss of
  power can interrupt deletion.

The panel returns Home before submitting either control. The regular
print page follows a verified active job. Neither Home nor a button press
proves that a continuation started. Disconnects, changed evidence or a
timeout while waiting cancel the release. The same single-use admission
and checkpoint consumption apply as for local resume. Always inspect
after an uncertain outcome. The panel receives opaque offer and release
identifiers through local Klippy status, without the private job record.

### Interrupted automatic Box jobs

Use the same [inspection and single-use release](#interrupted-external-spool-jobs)
only with an automatic `--colours` plan that includes measured `transit`
bounds. A single-lane profile uses the confirmed path described above.
Recovery never runs at boot. Do not enable it on unqualified equipment.

* Compare `record.box.tool`, `mapping`, `present` and `auto_reload` with
  the actual spools and the interrupted job. A logical tool may have
  moved to a spare. Presence switches cannot identify a spool replaced
  while power was off. Abandon recovery if any identity is uncertain.
* Verify the cold machine is at the measured station entry with the
  same tramming, mesh and origin. The guard must be disarmed and both
  the shared path and printer inlet clear. Verify the entire station,
  purge and travel route is clear of the part. The saved XY must be
  inside `transit.area` and `travel_z` at least 5 mm above the saved Z.
* On release the controller checks the live inventory and counters again
  after scanning the selection. It loads the saved lane, heats and purges
  for its material, then lifts and traverses under supervision. The SD
  preamble descends at the saved XY. Earlier tool changes are skipped.
  The remaining tool commands use the saved mapping. A lost future spool
  or changed reload policy prevents admission. Acceptance indicates
  submission only. Monitor the feed, `colour.phase` and print status.

Before a tool transfer or final automatic unload the controller retires
the last record and drops outstanding motion callbacks for that lane.
Failure to confirm retirement within five seconds stops the change.
Recovery becomes possible again only after a new eligible marker is
durable. There is no continuation from the middle of a transfer.

### Attended cold preparation

Use `printctl.py prepare --yes` only after individually qualifying homing,
both Z drives, the probe offset and the whole probing area on the bench.
Clear the bed and travel area and check the nozzle and probe. Start idle
and cold with no selected file, pending filament change or pause. Disarm
the Box first and resolve any loading or colour fault. This cycle uses the
commissioned stock probe. Use the separate steps for a Beacon profile.

Keep the client connected. The private `plus4/prepare` endpoint checks
the service instance and sample time, then holds the Klipper command lock
through mesh clearing, full homing, Z tilt adjustment, Z homing and mesh
measurement. It waits for movement to finish between commands. Successful
completion requires all axes homed, applied Z tilt, 9×9 finite measurements
and a 25×25 interpolated surface. It leaves the mesh active in memory.
It never requests `SAVE_CONFIG`, heating, filament handling or print start.

Monitor `plus4_handover.preparation` in `status` from another local session.
`abort-prepare --yes`, `cancel --yes` and `cooldown --yes` request interruption
during preparation. A `stopping` response acknowledges the request only.
The controller checks interruption, connection loss, the 30-minute deadline
and cold job conditions at probe samples and command boundaries. An active
move can still finish. This is not an emergency stop. A fault records the
step and a failed mesh run clears the surface while Klipper is ready.
Inspect the machine before retrying. There is no automatic retry.

After homing, [Fluidd levelling](SLICER.md#levelling-from-fluidd) can
tram the bed, probe a mesh or switch between verified session profiles.
This requires a separate bridge option and the same cold bench conditions.

The [standalone Adjust option](SLICER.md#standalone-levelling-from-adjust)
requests this cold cycle from the paired touchscreen without a print file.
With either bridge route, [heated levelling](SLICER.md#heated-levelling)
can add an attended bed warm-up before standalone calibration. It requires
a separate opt-in and leaves the local preparation commands unchanged.

After `complete`, verify the mesh and clearance and wait for idle status.
The last cycle result does not certify the current machine position.
An automatic colour job still needs the measured service entry position
and all of its usual start checks. Cold preparation does not compensate
for thermal expansion. Qualify the result at the intended print conditions.

### Attended preparation and start

On a commissioned external-spool printer with a qualified stock probe,
`printctl.py prepare-start --job FILE --yes` combines the cold cycle with
a print. Check the job, filament, nozzle, bed and clearances first.
Only use this after qualifying the full preparation and print sequence
separately. Remain present. **The job can heat and move immediately after
probing without another confirmation.** This command rejects Beacon and
Box profiles.

The local client stages the file before requesting the cycle. Klipper holds
the command lock and checks the selected file before homing. Throughout
preparation, the same open file must stay selected, inactive and at byte
zero. Immediately before dispatch the service checks the file identity,
size and modification times again. The native `M24` path rescans the
selection and applies the normal SD preflight. Until dispatch, an
interruption discards the selection and an interrupted mesh is cleared.

Keep the client connected and monitor `plus4_handover.preparation`.
Use `abort-prepare --yes` during `running`. Once `dispatching` begins,
use ordinary print cancellation even if the client disconnects. `started`
describes the handoff. Follow `print_stats` for the actual job state.
There is no automatic retry or broker command for this cycle.
The [optional panel levelling control](SLICER.md#panel-levelling)
requests the same cycle from the 2.1.3 preview. It also checks that the
initiating panel remains connected at preparation checkpoints.

The packaged rehearsal rejects an unmapped tool before homing, aborts
a selected job at a synthetic probe trigger, then runs a complete cold
cycle and a combined start through a filament pause and print end.
Physical trigger accuracy, thermal drift and clearance remain unverified.

### Attended Box preparation and start

**Simulation only.** `printctl.py prepare-auto --job FILE --yes` links the
qualified stock-probe cycle to [automatic multicolour printing](#automatic-multicolour-printing).
The [panel levelling control](SLICER.md#panel-levelling) supports this
path for a local operator. Desktop and broker starts cannot request it.
Use a clear bed, cold printer,
disarmed guard, settled spools and empty path and inlet. Stay present.
**Feed, heating, purge and printing can follow probing without further input.**

This requires a separate `prepare` object inside the commissioned `automatic`
profile. Measure `area` as `[min_x, min_y, max_x, max_y]` in machine coordinates
and `travel_z` in mm. Qualify the full lift from the actual mesh endpoint,
straight crossing and descent at the service entry. Both endpoints must
be inside the rectangle and at least 1 mm below the travel height.
The software checks these bounds only. It cannot detect obstructions.
An existing tool-change or end-unload route does not enable this command.

The service checks the job and chooses all required lanes, including any
eligible spares, before homing. It keeps the selected file open at byte
zero. At probe samples and between commands it checks for an empty inlet
and unchanged Box presence, lane counters, path transitions and encoder
count. After the mesh, it checks the approach in segments of at most 5 mm
at 5 mm/s. A failed approach clears the mesh while Klipper is ready and
releases the inactive selection. Inspect the printer before retrying.

Use `abort-prepare --yes` while `preparation.phase` is `running`, including
the `entry` step. Use `abort-change --yes` during feed and `cancel --yes`
for the job. A `started` reply indicates handoff to the automatic controller
after cold feed. Follow `plus4_handover.colour` for stability, arming and
priming, then `print_stats` for the job. The packaged replay checks early
tool rejection, probe interruption, a fresh mesh, approach, initial feed,
two tool changes, panel status, completion and Box step counts.

### Inspect a manual load

For an attended bench observation, begin with the commissioned lane
present, both paths clear, the guard disarmed and no file selected.
Capture `printctl.py trace-load` output privately. The first two records
mark the selection and intended load for replay only. The command reads
Klippy objects through the inlet transition for at most two minutes.
It stops on a changed service instance, a gap of a second or more, or
loss of idle supervision. Discard incomplete recordings.

Use the [transport replay](../box/README.md#replay-a-material-change-offline)
on a development machine with explicit observation and stall deadlines.
Check for distinct path and inlet transitions with new encoder edges.
Recordings can miss events between samples. Even a successful replay
cannot establish motor direction, distance per step, permissible travel,
drive force, nozzle engagement or cutter clearance. Confirm the physical
load independently. No trace enables an actuator or qualifies a printer.

### Calibrated cold load

**Experimental bench code.** Do not enable motor output on an unverified
device. First verify the machine following the [Klipper checks](https://www.klipper3d.org/Config_checks.html).
Separately verify the drive mapping, enable polarity, direction, free
travel, step scale, filament path, encoder spacing, switch order and
stopping clearance on the actual mechanism. Keep an independent physical
stop available. Neither the trace nor a software timeout establishes that
the motor can turn safely. A feed stops at the printer switch and does
not establish that the extruder grips the filament.

Use a manual `trace-load` capture from the matching guarded profile
without motor output. Add both `--feed-trace FILE.jsonl` and
`--feed-calibration FILE.json` to the offline provisioner with the same
`--box-slot`. The trace needs this version of the companion to include
the machine, Box and slot fingerprint. The provisioner replays the
sequence with a one-second freshness bound, a 30-second encoder timeout
and a 120-second operation limit. It keeps the digest and limits in the
approved profile. Keep both input files private.

Calibration is one JSON object with exactly these fields. Values must
come from independent measurements. The ranges are software ceilings.

| Fields | Meaning |
| --- | --- |
| `machine`, `box`, `slot` | The exact machine ID, persistent Box path and lane from commissioning. |
| `trace_sha256` | Lowercase SHA-256 of the complete JSONL file, including line endings. |
| `invert_dir`, `rotation_distance` | Boolean direction inversion and measured millimetres per rotation (10–20) at 16 microsteps. |
| `step_mm`, `gap_mm` | Distance per increment (0.25–2) and maximum travel without an encoder edge (one increment to 30 mm). |
| `path_max_mm`, `total_max_mm` | Maximum travel from the starting position to the shared path (up to 250 mm) and to the inlet (at least another increment, up to 1600 mm total). |

Only the commissioned lane receives a stepper definition. The standard
manual stepper, jog and forced-move commands cannot operate it. A separate
private socket request starts the load. Boot, insertion, print start,
runout and touchscreen gestures never start feeding.

With the lane present, both paths clear, guard disarmed and printer idle
and cool, `feed --yes` advances at 4 mm/s with 20 mm/s² acceleration.
Each increment completes before another is requested. The controller
checks sensor order, counters, independent encoder progress at each
switch, travel budgets, job and heater state, client connection and a
20-minute deadline. Loss of supervision or `abort-feed --yes` stops
further increments when control returns. Already queued motion can finish.
The controller attempts to disable the drive on every exit. Check the
reported phase, actual motion and motor state independently.

At `awaiting_confirmation`, check the complete load and finish engagement
manually before `confirm-loaded --yes`. A fault requires inspection,
manual clearance and `reset-feed --yes` with stable empty paths. There
is no automatic reverse, retry or recovery of a partially fed spool.
A disconnect or reboot discards the in-memory latch. Inspect the path
before issuing any new request.

### Supervised multicolour printing

**Simulation only so far.** Keep the machine attended. The Box encoder
and two switches cannot establish a clean cut, free withdrawal, extruder
grip or a clear nozzle. Do not use the rehearsal coordinates, distances
or temperatures on hardware. Verify the [drive checks](#calibrated-cold-load)
for each lane and independently qualify cutter travel, waste disposal,
clearances and purge quantity. Keep clear of moving and heated parts.

For offline provisioning add `--box-slot SLOT --colours PLAN.json`.
Leave out the single-lane `--feed-calibration` and `--feed-trace` flags.
Supply one JSON object with exactly these fields.

| Field | Required measurement or mapping |
| --- | --- |
| `tools` | Map two to four consecutive names starting at `T0` to distinct `slot0` through `slot3` on Box 1. `T0` must match `--box-slot`. |
| `service` | The [service path](../printer/service.py) with XY pairs `entry`, `approach`, `cut`, `chute`, `brush_start`, `brush_end`, one `z`, a clear rectangle `clearance` ordered as min X, min Y, max X, max Y, `purge_mm` and `wipes`. |
| `hotend` | Default integer change temperature in °C, also the T0 target for [per-tool materials](#commissioned-materials). The profile accepts 170–300. Klipper heater and extrusion limits still apply. |
| `park_mm` | Measured additional reverse travel after clearing the shared switch, common to all lanes, 0.25–30 mm. Include this in each total travel budget. The encoder may no longer see this segment. |

Place a matching calibration and manual trace beside the plan for every
mapped slot, for example `slot2.json` and `slot2.jsonl`. Capture each
trace separately using the guard-only profile for that lane on the same
machine and Box. Provisioning replays every trace. Review the resulting
`commissioned-colour-v1` manifest and its new digest. Only mapped lanes
receive driver definitions. Plain profiles keep their existing behaviour.

1. Review the entire job and use bare [slicer tool selections](../box/README.md#supervised-slicer-tool-changes).
   Start on `T0`. Before **each change**, the slicer must take the toolhead
   safely from the part to the exact physical `entry` XY and service Z.
   Account for offsets, bed mesh and the growing part. Plan the return
   path from entry in the job too. The controller checks raw Klipper
   toolhead coordinates within 0.001 mm. It cannot plan a collision-free
   transit or verify the actual position. Omit duplicate slicer cutting,
   unload, purge and wipe commands.
2. Manually load and check `T0`, then use `confirm-loaded --yes` and
   `start-colour --job FILE --yes` after normal print preparation.
   Repeating the current tool does nothing. A different mapped tool
   pauses the job. With the original path intact, XYZ homed and the hotend
   within 5 °C of the specified target, the controller moves to approach,
   cuts and retraces the stroke to entry.
3. Check `plus4_handover.colour.phase` and `plus4_tools.pending_tool` in
   `status`. At `check_cut`, independently verify separation and free
   withdrawal before `transfer --yes`. The old drive reverses until the
   inlet and then the shared switch clear, then parks. The next drive
   advances to the shared switch and then to the inlet. Separate encoder
   evidence is required at both transitions in each direction.
4. At `check_load`, verify the new strand is gripped and the chute and
   brush are clear before `purge --yes`. This re-arms the guard, purges
   at the chute in increments of at most 1 mm, wipes, returns to entry
   and requests guarded resume. Verify printing, the active tool and
   the change count. If the job finishes on another lane, disarm while
   idle and manually restore and confirm `T0` before the next job.

Both prompts expire after 120 seconds. Heater targets can stay active
while paused. Keep the transfer and purge clients connected. The panel
can display pending tool changes and request cancellation. Neither a
panel gesture nor `resume-filament` supplies the two confirmations.
Use `abort-change --yes` during a change or `cancel --yes` for the job.
Queued motion can finish. A change fault latches the service and attempts
cancellation. Verify motion has stopped and heaters are off. Inspect and
clear the mechanism before [resetting the colour fault](#recover-from-a-colour-fault).
There is no automatic retry or resumption across a restart.

### Automatic multicolour printing

**Experimental, verified in simulation only.** One explicit job start
authorizes initial loading, priming and all mapped tool changes in that
file. No operator confirmation is required during a successful run.
Keep an independent physical stop available and attend bench tests.
The shared encoder reports transitions, with no direction or lane
identity. The controller cannot directly sense the blade, identify a
partially cut strand, verify actual nozzle flow or detect a full chute.

For this mode, extend the [supervised plan](#supervised-multicolour-printing)
with an `automatic` object containing both measurements below. Obtain them
independently for the actual path. The same values apply to every lane.
The provisioner creates a separate `commissioned-automatic-v1` manifest.
Omitting the object retains the supervised prompts. A boolean cannot
enable automation.

| Field | Purpose |
| --- | --- |
| `release_mm` | Maximum paired reverse travel before the printer inlet must clear after cutting. At least one lane increment. |
| `engage_mm` | Paired forward travel at the chute after reaching the inlet. At least the calibrated encoder gap. |

Both settings have software limits of 0.25–50 mm. Use increments of at
most 1 mm. Allow for engagement in each lane's total feed budget and
parking in its reverse budget. The purge distance must cover at least
twice every lane's maximum encoder gap. The controller counts engagement
and purge separately. Include both in the waste and clearance assessment.

1. Begin cold, disarmed, homed, trammed and meshed at the exact measured
   service entry. Load the source spools to their measured starting
   positions with the shared path and printer inlet empty. Allow the
   inputs to settle for two seconds. An occupied path cannot establish
   which lane supplied it.
2. Use `start-auto --job FILE --yes` for a reviewed job. The opening
   `PRINT_START` hotend target must match the first tool's commissioned target. Select the first
   mapped tool before motion and omit `M600`. A nonzero initial selection
   may follow only `PRINT_START`, layer statistics, `M73`, `G90`, `M82`
   or `M83`. An explicit `PAUSE` still needs an operator to resume.
   Use the same entry and return requirements as for supervised changes
   unless you have configured automatic parking below.
   The service scans the open file and checks all required lanes before
   feeding. It loads the first requested tool directly, using an eligible
   spare if needed. It waits for stable inputs and rechecks the file
   through native SD preflight. A job using only `T1` needs no spool
   in the `T0` lane. The commissioned mapping still begins at `T0`.
   `initial_stable` acknowledges the cold feed only. Monitor `status`
   for the rest of the job.
3. After normal heating, the service moves to the chute, advances the
   Box and extruder together, then disables the Box drive. It waits for
   a quiet encoder and requires new edges in at least two separate
   extruder-only purge increments, enforcing the maximum gap throughout.
   It wipes and returns to entry before the first slicer move.
4. Each actual tool change pauses SD dispatch, cuts, retracts both
   drives until the inlet clears, then withdraws and parks the old
   strand with its Box drive. The service feeds the replacement, checks
   stable switch evidence, re-arms the guard, repeats the chute sequence
   and resumes the same job. The paired panel shows automatic phase
   titles on the print page. The packaged pause macros may still log
   manual change messages. Do not intervene during the sequence.
5. Check `plus4_handover.colour` for the phase, change count and fault
   reason. A fault stops the sequence and attempts cancellation.
   Use `abort-change --yes` during the sequence or `cancel --yes` for
   the job. Queued moves may complete. Inspect the mechanism and verify
   heater shutdown before recovery. No retry or restart is automatic.
   By default the final strand stays loaded. Before another automatic
   job, restore the cold, disarmed, clear starting condition.

### Automatic unloading at print end

**Simulation only.** To finish an automatic job with the shared feed
path empty, supply an `end_unload` object inside `automatic`. It requires
a measured `area` and `travel_z` with the same constraints as
[automatic parking](#automatic-parking-for-slicer-changes). This is a
separate route because the final slicer position may be outside the
normal printing area. Omit `end_unload` to retain the loaded strand.
The profile digest covers the new measurements.

Check the last commanded XYZ, the complete part and all fixtures. The
route must include the service entry and the final raw position, with
at least 1 mm of lift available. Allow for offsets and mesh transforms.
Verify room for the entire outward and return paths. The move to the
station descends to the measured cutting height and can collide with a
completed part. There is no collision sensor. Keep the hotend at the
commissioned temperature through the final command.

1. Preflight records the final tool, exact `PRINT_END` or `END_PRINT`
   command and its byte range. Only this command on the verified SD job
   can initiate automatic unloading. A cancellation never initiates it.
2. After the last queued moves drain, the service verifies job ownership,
   hotend, guard, current tool and spool, including any spare selected
   during the print. It lifts and travels to the station in short steps,
   cuts and withdraws that lane using its measured release and park limits.
3. The inlet switch stays enabled. During the commanded withdrawal the
   controller handles its falling edge directly and temporarily suspends
   the ordinary inlet runout callback. It restores the callback on success
   or failure. The Box guard continues sampling. Inlet release must precede
   shared path release, with new encoder evidence at each transition.
4. The drive must be off and the inlet, shared path and encoder must
   remain clear or stationary for two seconds and through return travel.
   Once back at the slicer's final XYZ, the controller clears the guard
   for that withdrawal, restores the original mapping and runs the
   native shutdown macro. Check `plus4_handover.colour.unloaded_slot`,
   the disarmed guard, the completed job and heater targets. The printer
   still needs fresh preparation before the next print.

Use `cancel` or the paired cancel dialog to interrupt a final operation.
The controller latches an unload fault, requests shutdown and leaves an
ambiguous path for inspection. No automatic second cut, automatic reload
or blind return move follows a failure. See
[recovery](#recover-from-a-colour-fault).

### Commissioned materials

**Simulation only.** The optional `automatic.materials` table binds a
material, nozzle target and default purge length to each logical tool.
Supply the entire table when commissioning the profile. Each spare must
carry the same material as its primary lane. Confirm every spool manually.
Neither a presence switch nor a label entered by a client proves what is
on a spool. Client labels and RFID reports cannot change the table.

This two-tool example uses synthetic values for the packaged replay.
Do not use these temperatures or distances to commission a printer.

```json
{
  "materials": {
    "T0": {"filament_id": "PLA01", "hotend": 205, "min_temp": 190, "max_temp": 220, "purge_mm": 1},
    "T1": {"filament_id": "PLA02", "hotend": 215, "min_temp": 200, "max_temp": 230, "purge_mm": 1.5}
  }
}
```

- Use five uppercase letters or digits for each preset ID. All temperatures
  are integer °C between 175 and 300. T0 must agree with the profile's
  `hotend`. Each target and its ±5 °C tolerance must fit **every** material
  range because the previous material remains in the nozzle during a change.
  These limits cannot establish chemical compatibility, flow or print quality.
- The purge length is in mm of filament, excluding engagement. It must
  cover twice the largest encoder gap of the primary and spare lanes
  for that tool and cannot exceed 100 mm. A measured
  [directional entry](#purge-length-by-colour-transition) takes precedence.
- Before feeding, the service checks the opening target against the first
  tool, including a nonzero initial selection. Explicit `M104`, `M109`
  and `SET_HEATER_TEMPERATURE` extruder settings must match the selected
  tool. A shutdown inside the job is refused. Use the native print end.
  These checks cover supported job syntax. Review all custom macros.
- The outgoing target stays in effect through withdrawal and loading.
  After arming the new lane the controller sets the destination target
  through Klipper. A change in temperature holds the paused job at the
  service entry in `material_wait`. The screen shows `Auto Nozzle temp`.
  The controller requires two continuous seconds within ±5 °C before
  travelling to the chute. The time limit is 180 seconds.
- During this wait the encoder must remain still, the same guard must
  remain armed and the SD pause, switches and nozzle must pass
  supervision. A fault cancels the job. Use `cancel --yes` to interrupt
  the wait and verify shutdown before handling the printer.

`plus4_handover.colour.materials` reports the configured IDs and targets.
Omitting the table keeps the single-temperature behaviour. The same
profile, preflight and transition checks apply to starts from the
command line, panel and client bridge.

### Purge length by colour transition

For different purge lengths in each direction, add a `purge_by_tool_mm`
object to `automatic`. Each row names the outgoing logical tool and each
entry names the incoming tool. This layout illustrates the units and
direction only. Measure the lengths for the actual filament pair and
verify chute capacity before commissioning.

```json
{
  "purge_by_tool_mm": {
    "T0": {"T1": 18},
    "T1": {"T0": 32}
  }
}
```

The values are millimetres of filament, excluding the paired engagement
stroke. An entry must cover at least twice the largest encoder gap among
all primary and spare lanes of its destination and cannot exceed 100 mm.
The controller rejects unknown tools, empty rows and same-tool entries.
Initial priming, same-colour runout recovery and omitted directions use
the destination material's `purge_mm` when configured, otherwise
`service.purge_mm`. Spares inherit the logical tool's colour.
A runout during a pending colour change uses the requested direction.

The feeder tracks calibrated travel and encoder gaps in decimal
millimetres until it sends each move to Klipper. This keeps increments
such as 0.3 mm from accumulating rounding errors at a travel limit.
The encoder must still provide independent evidence after engagement.

### Automatic parking for slicer changes

**Experimental and simulation-tested only.** To let a bare `T1` or `T0`
change tools away from the station, add a `transit` object inside
`automatic`. Supply exactly `area` and `travel_z` as defined in the
[runout table](#automatic-recovery-from-active-runout). These settings
apply independently of `runout`. The cold start still requires the exact
service entry. Omit slicer moves to and from the station for these changes.

Qualify the whole travel area for this job, including offsets, mesh,
fixtures and the growing print. The controller cannot sense an obstruction.
It checks the native SD pause and the raw toolhead position before it
lifts to `travel_z`, crosses to the station and descends to entry.
It samples the guard between segments of at most 5 mm at 5 mm/s.
A pause outside the area or too high for the lift cancels the change
before station travel. After the wipe, the controller reverses the route
and checks the saved pause and coordinates before resuming the job.
Repeating the active tool skips the entire trip.

### Standalone Box loading and unloading

**Simulation only.** This option enables attended loading, replacement
and unloading without a print. It requires the automatic profile above,
a separately measured route and [manual control in the slicer bridge](SLICER.md#standalone-box-controls).
The service can move the head, operate the cutter, drive a lane and
heat the nozzle after one accepted command. Stay at the printer with
an independent stop available.

Add a `standalone` object inside `automatic` only after measuring
`area` as `[min_x, min_y, max_x, max_y]` and `travel_z` in millimetres.
Verify that the entire lift, crossing, descent and return are clear
for every allowed starting position. Both the current tool position and
the service entry must be inside the area and at least 1 mm below the
travel height. This permission is independent of `prepare`, `transit`
and `end_unload`. Keep the bed clear and confirm homing, Z tilt, mesh,
feed calibration, cutter clearance, compatible material and purge limits
first. The bridge cannot verify physical clearance or blade operation.

The [controller](station.py) rechecks the motion timestamp, mapping,
path counters, spool presence and guard before leaving the start point.
The route uses the same segmented travel as a print change. The three
operations use the following sequence.

- An empty path load advances to the inlet with both switch transitions
  and encoder evidence. After the guard settles, the controller arms
  the lane, heats to its commissioned target, engages the extruder,
  checks for independent pull, purges and wipes.
- An unload requires the active guard and an unchanged lane identity.
  It heats the nozzle, cuts, checks paired release, withdraws and parks
  the tip. The controller waits for a clear path before returning.
- A load of a different lane first withdraws the guarded strand.
  The controller keeps the original lane counters through the cut and
  requires a confirmed path release before starting the requested drive.
  It uses the new material target and the directional purge budget.
  Only the requested lane is eligible, even with automatic reload on.

On success the controller switches off the heaters, returns to the
original XYZ position and restores the logical extrusion coordinate.
A load leaves the guard armed. Unload the lane before starting a job
that expects an empty path. A fault stops the sequence and requests
heater shutdown. No return move or retry runs after a fault. Inspect
the tool position, both filament paths, cutter, guard and heater
targets before [resetting the fault](#recover-from-a-colour-fault).

#### Eject a Box spool

Ejection is off by default. To commission it for attended testing, add
`eject_mm` inside `automatic` alongside `standalone`. Map each eligible
physical lane name (`slot0` through `slot3`) to its own measured maximum
reverse travel in millimetres **from the parked position**. Omit lanes
that have no measurement. The limit must cover at least one calibrated
`step_mm` and cannot exceed either `total_max_mm` or 250 mm. These are
software bounds. Establish physical limits, switch polarity and clearance
on a bench before enabling the feature. The shared encoder cannot prove
movement of the parked tip.

Use the [QIDIStudio or panel command](SLICER.md#standalone-box-controls)
only with the spool in its known parked position or guarded in the
extruder. A lane switch alone cannot establish the tip position.
A guarded spool goes through the complete heated unload, return and
disarm first. A parked spool requires an empty path and inlet, and the
controller leaves the head, nozzle and extruder alone. Another guarded
lane blocks ejection. Only the selected motor reverses in the eject
phase. The controller checks after every increment, disables the drive
on exit and requires a single transition to absent followed by two
stable seconds. A limit without release, an unexpected switch or encoder
transition, a change of guard or a stop request latches a service fault.
Inspect the spool by hand before retrying.

The 2.1.3 controller routes `EJECT_FILAMENT_CONTROL` through
`BoxAdapterV1.eject` to `button_box_unload`. The independent controller
uses its own travel limits and retains switch supervision throughout.
Physical release, spool winding and switch timing remain unverified.

### Automatic spool insertion

**Enabling this feature authorises motor movement when you insert filament.**
It is off by default. Keep hands clear of the rollers. Only enable it for
attended tests after [measuring each lane](../HARDWARE.md#evidence-required-to-replace-the-simulated-fixtures).
The [stock insertion path](../../docs/firmware/FIRMWARE-2.1.3-CONTROLLER.md)
can run a lane home from a callback. Here the callback only records inputs.
The independent host checks the polled Box on the Klippy reactor. The
low-level `auto_insert` field stays false.

In a commissioned automatic colour plan, `automatic.insert_mm` maps each
eligible physical lane (`slot0` through `slot3`) to its measured maximum
first approach from the presence switch to the shared switch, in mm.
Omit untested lanes. The limit must be at least one `step_mm` and at most
250 mm. Each of the next two approaches uses `path_max_mm` from the
parked position. Each reverse stroke has at most `gap_mm` to clear the
switch and continues a further `park_mm`. The sum of all six maximum
strokes including the three parking distances must fit `total_max_mm`.
Keep the feature off if the encoder cannot register movement on both
sides of each switch transition within these limits.

The host needs two seconds of cold idle observations with a clear
disarmed path and no selected file. A single new lane presence edge
reserves the controller for another two seconds of checks. An already
present spool, simultaneous changes, lost observations or changes while
busy cannot queue a future start. An [enabled stationary read](SLICER.md#automatic-stationary-reads)
runs before motion if the reader has only this spool. A failed query
stops the operation. A shared reader with another spool skips identification.

Only the chosen lane moves, in measured increments at 4 mm/s with
20 mm/s² acceleration. Each approach and release needs new encoder
evidence. After the third release and retreat the motor turns off and
the controller checks for two stable seconds. The guard remains disarmed.
The printer inlet must stay clear. No print, heating, toolhead movement
or extrusion is requested. Use `abort-change --yes` or the client flow stop
to interrupt. An in-flight increment can finish. A fault prevents
automatic retries. Inspect the tip position and clear the path before
[resetting the fault](#recover-from-a-colour-fault).

### Automatic spare lanes

With `T0` and `T1` on `slot0` and `slot1`, choose one of these assignments
inside `automatic`.

- `"spares": {"T0": "slot2", "T1": "slot3"}` reserves one spare per tool.
- `"spares": {"T0": ["slot2", "slot3"]}` gives `T0` two ordered spares
  and leaves `T1` without a spare.

Each primary and spare needs a distinct local lane,
calibration and matching trace. The four physical lanes are shared
between primaries and spares. An omitted assignment disables substitution
for that tool. Check the material, colour and temperature compatibility
yourself. A presence switch cannot identify the material.

With spares configured, `automatic.auto_reload` sets the initial policy.
It defaults to `true` to preserve existing commissioned plans. Use
`"auto_reload": false` alongside `"spares"` to start with substitution
disabled. Without a spare plan, omit this option. Check
`plus4_handover.colour.auto_reload` for the current policy. A null value
means no spare plan. [QIDIStudio can change the setting](SLICER.md#automatic-reload)
before a job. Disabling it keeps ordinary tool changes between available
primaries. A missing required primary stops preflight before feeding.
Losing a destination before cutting or exhausting the active spool
stops the job for inspection instead of selecting a replacement.

With reload enabled, the service chooses the primary when available. If it is empty during
preflight, the service can use the first available spare, including for
`T0`. If a parked lane goes empty during printing, the service checks the
destination again **before cutting**. Substitution requires a spare that
was present from the start with an unchanged lane counter. A disappearing
and returning spool cannot be identified as the original spool. Ambiguous
changes stop the job. A tool can advance only to a later spare in its
list. Refilling an earlier lane does not reset the order during the job.
Check `plus4_handover.colour.using_spares` for
substitutions and `plus4_tools.mapping` for the complete active mapping.
Disarming restores the primary mapping.

With `transit` enabled, the service also handles one loss of the parked
destination while travelling to the cutter. It requires a single change
on that lane, unchanged counters everywhere else, the original active
feed and both downstream switches. Only a later, independently calibrated
spare with unchanged identity is eligible. The controller finishes parking
and waits at entry for at least two seconds of stable guard readings.
The socket reports `spare_wait` and the print page shows **Checking spare**.
If the pause fails to settle in 30 seconds, a lane changes again or the
head leaves entry, the service cancels before cutting. This substitution
counts as part of the requested colour change. It does not increment
`runouts_recovered`. Once cutting starts the destination is fixed.

For print-time stall protection, optionally add `motion_distance` inside
`automatic`. Supply a positive, independently measured limit of at most
30 mm, valid for every configured lane. Follow the
[encoder calibration procedure](../box/README.md#calibrated-encoder-stall-check).
This checks extrusion history during active SD printing. Omitting it
preserves observation only during printing. Feed and purge keep their
separate encoder limits in both cases.

### Automatic recovery from active runout

**Experimental and simulation-tested only.** This recovers one specific
event. The active lane goes empty while the shared Box path and
printer inlet still contain the remaining strand. The service can switch
to the next eligible spare without operator confirmation. If that spare
runs out later, the same checks apply again. Exhausting the list stops
the job. Profiles without `runout` still stop on active loss.

To opt in, supply `spares`, a measured `motion_distance` and a `runout`
object inside `automatic`. All five fields below are required. Keep the
measurements private. Never use fixture settings for a live machine.

| Field | Meaning in millimetres |
| --- | --- |
| `area` | [min X, min Y, max X, max Y] in raw toolhead coordinates. Include the service entry and every eligible pause point. |
| `travel_z` | Absolute height for unobstructed horizontal travel across the entire area. Must be at least 1 mm above the paused Z and service Z, at most 285 mm. |
| `path_max_mm` | Maximum extruder advance before the remaining strand must clear the shared switch, 0.25–250 mm. |
| `tail_min_mm` | Earliest permitted inlet release after the shared switch clears, at least 0.25 mm. |
| `tail_max_mm` | Latest permitted inlet release, at most 1600 mm and within the travel limit of every lane with a later spare. The release window must span at least one calibrated step. |

Qualify this route for the specific job, including the whole growing
part, any other objects or fixtures, the vertical lift, descent at entry
and the reverse path. The controller checks the declared area and height.
It cannot detect collisions or prove actual clearances. Independently
verify that the chute can accept the entire remaining strand plus the
normal purge, and that the material and hotend can sustain that extrusion.
After the strand leaves the Box encoder the only remaining indication
of its passage is the inlet switch. Neither switch measures nozzle flow.

1. The guard pauses SD playback. Recovery requires exactly one loss on
   the active lane, no other lane change since arming, an unchanged
   spare at detection, the original occupied path and two stable seconds. The
   controller records the native pause state and rejects changes to
   the file position, job, paused coordinates or saved state. A manual
   pause cannot authorize recovery.
2. The toolhead lifts, crosses to the station, descends at entry and
   moves to the chute. The cutter and empty lane motor stay idle.
   The extruder advances at 1 mm/s in calibrated increments. The
   shared switch must clear with encoder evidence before the inlet
   clears. Premature or late inlet release, encoder reset, renewed
   Box motion after clearance or a reoccupied path stops recovery.
3. Only after both switches clear does the service feed the spare.
   It verifies the switch order, re-arms the guard and runs the usual
   engagement, independent pull test, purge and wipe. It reverses the
   measured route and verifies the paused position before guarded
   resume. The slicer's logical tool and extrusion coordinates persist.
4. Monitor `plus4_handover.colour.phase` on the local socket. The paired
   print page shows the runout pause and recovery stages. A completed
   recovery increments `runouts_recovered` separately from commanded
   tool `changes`. `using_spares` shows the selected route before recovery completes.
   Use `abort-change --yes` to interrupt recovery. Queued moves can finish.

### If the selected spare goes empty during the pause

During `runout_wait`, the paired panel and
`plus4_handover.colour.pending_spare` show the proposed lane for a
same-colour replacement. The tool mapping stays unchanged until the
controller starts recovery.

If the selected spare goes empty in a separate sensor sample after the
original runout, the controller can advance once to the next verified
spare before any station travel. Both downstream switches must remain
occupied. Only the selected spare's lane counter may increase, by exactly
one. The controller waits for at least two more stable seconds within
the original pause deadline. A returning spool, another lane change,
an empty list or interrupted supervision stops recovery. A simultaneous
loss of both lanes cannot qualify. Once travel begins, the controller
will not substitute another lane.

### Runout during a slicer colour change

If both `transit` and `runout` are configured, the active lane can also
run out while a slicer tool request is settling, before station travel.
For example, `T0` may go empty just after the job requests `T1`. With
the original `T1` pause still intact, the service clears the `T0` tail
at the chute and loads `T1` directly. The cutter and empty drive stay
idle. The next `T0` request selects its verified spare.

The paused position must qualify for both travel plans. The service
uses the measured `runout` route for the entire round trip. The original
tool must have an eligible spare, and the requested lane must still hold
its original spool. The controller checks the pending tool, source lane,
mapping, saved position, SD job and native pause throughout the transfer.
A manual pause, another lane change, lost downstream evidence or an
obstructed tail stops recovery. Active loss after parking has begun
also stops the job.

The panel shows **Runout pause** with the requested tool. After a
successful resume, both `changes` and `runouts_recovered` increase by
one. The exhausted tool keeps its old mapping until it is requested
again. The spare remains parked until then.

### Recover from a colour fault

Without the measured runout profile, active loss still stops the job.
A missing downstream strand, a latched stall, a changed spare or an
interrupted transfer also stops recovery. Automatic jobs attempt
cancellation and heater shutdown in these cases. Queued moves can
finish. Check the actual machine and heater targets independently.
Read `reason` and `fault_phase` in `plus4_handover.colour`. During
service travel, a missing Box guard sample, a sample older than one
second or a backwards timestamp stops the sequence. An unexpected
guard reset, changed job, invalid encoder evidence and a latched stall
each have a separate diagnostic. A failed purge, ambiguous cut or
obstructed path needs physical inspection. There is no automatic retry
of the failed move.

Klipper sends the virtual SD file descriptor request to a worker. While
it waits, the Box guard can take a new sample. Comparing that sample
with a timestamp from before the request used to produce an intermittent
negative sample age during stabilisation or return. The controller now
checks supervision on both sides of the file check, using a fresh clock
reading after the worker returns. A check that takes more than one second,
a backwards clock or a stale sample at either end still stops the trip.
Cancellation, file selection and pause state are checked again before
movement. Cold feeding and initial heating also check for an abort after
the descriptor request.

After resolving the fault, `reset-colour --yes` clears the latch for
either colour profile without restarting the service. It binds the
request to the current service and fault. For two seconds it checks
that the printer is stationary, cool and idle with no selected job or
pending change, all configured Box drives disabled, both paths clear,
and stable lane and encoder counters. Stay connected through the reset.
An interrupted or refused reset leaves the fault latched.

A successful reset disarms the guard and clears the job reference.
It issues no motion, heat, file selection or resume command. Recheck
the machine and prepare a new job independently. A restart discards
in-memory fault details. Never infer physical clearance from a reboot.

### Print recovery

The operator's `restore` request checks the service PID and invocation,
then tries to acquire Klipper's G-code mutex without waiting. An active,
selected or paused job, pending filament change, queued motion, hot or
unknown heater or nonzero target blocks the request. On success the
service retains the lock until shutdown. If a response is lost after
this point, check status and retry restore instead of sending more work.

During orderly shutdown the service must confirm idle and cold state
before it can qualify for clean resume. Otherwise the next boot selects
stock. After a failure the host checks port release, then requires the
stock Klippy process to own the devices and independently confirm idle
and cold conditions before starting missing API and display services.
Failed verification leaves recovery pending. Stock boot enablement is
unchanged. Review the journal and retry `restore` after the underlying
problem is resolved. The service never restarts a job after a reboot.

## Reproduce the isolated service tests

```sh
python3 -m pytest -q unofficial/tests/test_handover.py
docker buildx build --platform linux/amd64 --output type=cacheonly \
  -f unofficial/handover/bench.Dockerfile unofficial
```

The Docker build downloads Ubuntu tools and boots a networkless x86-64
QEMU guest with real systemd, synthetic stock units and a notification
process. It substitutes hardware, archive and printer health checks and
shortens deadlines. Cases cover manual and repeated restore, blocked
stock restart, failed stock restart with retry, late activity, startup
failure and timeout, watchdog, runtime expiry and client loss. The guest
does not exercise the printer's kernel, serial devices or stock services.

The separate launcher check needs a local alpha.18 host ZIP and its
`SHA256SUMS` file in the archive directory. Use only a trusted build.
From the repository root run the following command.

```sh
docker buildx build --platform linux/amd64 --output type=cacheonly \
  --build-context archive=artifacts/unofficial/host-alpha.18 \
  -f unofficial/handover/arm64.Dockerfile .
```

This verifies the provisioned tree, invokes the ARM64 runtime under QEMU
as an unprivileged user, loads the Klippy extra and intercepts the first
serial connection. It cannot measure actual hardware startup time or
prove that a controller accepts the diagnostic configuration.

## Reproduce the power-cycle tests

```sh
docker buildx build --platform linux/amd64 --output type=cacheonly \
  -f unofficial/handover/power.Dockerfile unofficial
```

The isolated guest uses real systemd and a disposable ext4 disk for
the recovery record. The test invokes the pre-mount script on that
disk before mounting it. It substitutes the printer processes and
device, archive and health checks as in the service tests above.

The first boot qualifies and promotes the resident unit and shuts down.
A second boot resumes automatically. The harness kills the emulator
while the service runs and checks that the next boot stays on stock.
It repeats from the clean disk snapshot with a cut after the clean
marker and before unmount, then tests explicit revocation and repeated
restore. No real block device is passed to QEMU. These tests exercise
the recovery protocol independently of the printer's initramfs,
flash storage, controller firmware and electrical behaviour.

## Reproduce the print checks

From the repository root, use a trusted local archive directory containing
the verified ZIP and `SHA256SUMS`.

```sh
docker buildx build --platform linux/amd64 --output type=cacheonly \
  --build-context archive=artifacts/unofficial/host-alpha.18 \
  -f unofficial/handover/print.Dockerfile unofficial
docker buildx build --platform linux/amd64 --output type=cacheonly \
  --build-context archive=artifacts/unofficial/host-alpha.18 \
  --build-arg PRINT_MODE=1 -f unofficial/handover/arm64.Dockerfile .
docker buildx build --platform linux/amd64 --output type=cacheonly \
  --build-arg PRINT_MODE=1 -f unofficial/handover/power.Dockerfile unofficial
```

The first build installs a checksum-pinned PyJWT wheel for the host
bridge's [local account replay](SLICER.md#panel-local-accounts). The
replay runs without network access and checks login after a bridge
restart. The ARM64 Klippy runtime remains independent of that wheel.

The first test rebuilds the native helper in a scratch copy of the
packaged Klippy tree. Real Unix socket requests and virtual SD playback
exercise the local operator tool, a manual filament change, resume,
completion, cancellation and final command lock. The fixture supplies
homing, tramming, mesh, filament, sensor and clock inputs. All three
MCU streams go to files. A separate cold preparation replay starts unhomed
and supplies synthetic XY endpoints, Z probe triggers and MCU time. It runs
Klipper's safe homing, tilt and mesh routines, interrupts a probe from a
second socket, checks the cleared mesh, repeats the cycle and verifies the
interpolated surface with heater targets off. A second job fixture uses two synthetic
quarter-millimetre increments, verifies the resulting 118 steps on PC14,
replays the recorded switches, confirms the loaded lane and simulates
runout before another extrusion. It checks the actual pause, touchscreen
warning, two-touch cancellation and cold idle seal. The default fixture
emits no Box step packets. The original [feed fixture](feed_rehearsal.py)
remains file-only and excluded from provisioning. A third case exercises
the [commissioned loader](feed.py) over the real private socket with
synthetic switch inputs and file-output MCUs. It verifies the same packets,
runout, replacement, re-arming, one-time touchscreen resume and completion.
A fourth job changes from `T0` to `T1` and back, including a repeated
`T1`. It supplies synthetic confirmations, checks reverse and forward
packets on both lanes and verifies absolute extrusion after both purges.
A wrong entry coordinate must cancel without a cutter move and leave
heater targets at zero.
Three cases use a temporary loopback HTTPS service and a synthetic
certificate to request plate 2 over the authenticated bridge. Two check
the remote UID, ordinary resume, refusal at a filament prompt and
rejection of an old cancellation on the next local job. The third checks
automatic changes and decoded Box packets using the requested primary
lanes. The replay requires OpenSSL.

A [slicer import](SLICER.md#import-a-plus4-preset) replay uploads a
synthetic two-colour job over HTTP. It checks the native tool change and
extrusion after the slicer flush was removed, final withdrawal and return
to the slicer park, heater shutdown, both drives’ packet counts and the
idle seal. The file-output clock advances at motion waits for the long
round trip. Other replays verify object geometry, progress, pause and
cancellation through the Moonraker and OctoPrint interfaces.

Five cases use file-first HTTP uploads. They check native start, status,
selected settings, temperature queries, live history and job controls.
Clearing a cancelled job must preserve its saved file and history.
One case verifies Klipper shutdown. Three interrupt the native bed heater
wait through dashboard cancel, `breakheater` and the paired panel cancel
dialog. Opening the dialog alone must not cancel the job. Confirmation
must clear targets before the hotend receives a nonzero target.

Two further cases exercise cold homing, absolute and relative jogging,
fan and light outputs, three PID targets, extrusion, retraction, state
restoration, cooldown and speed, flow, fan and temperature changes during
buffered SD dispatch. All these cases use synthetic inputs and run without
a browser or vendor web build.

The automatic cases start from an empty path without any confirmation
requests. They check both drives' step packets and the paired touchscreen
title. Withholding encoder edges during the replacement purge must
cancel the job before resume and leave both heater targets at zero.
A four-lane case starts with an absent primary, then loses a second
parked primary. Only the two designated spare drives may emit steps.
Active lane loss and failed pull cases verify cancellation, refusal
of a reset with filament present, then cold reset without resumption.
The active runout replay pauses away from the service entry, clears the
tail, loads a designated spare and checks the final XYZ and absolute E.
Decoded Box packets must contain only the initial and spare forward
steps. With a blocked inlet, the spare must emit no steps and heater
targets must return to zero.
A combined replay changes to `T1` and back away from the station, then
exhausts the primary and first spare for `T0`. It checks XYZ, slicer E
and the selected lane after each return, plus the step packets on all
four drives. A second job uses relative travel and extrusion after
a change without runout support. The `slow-sd` replay delays the actual
descriptor worker and verifies that guard polls occur during both
stabilisation and return. The `park-loss` replay removes the requested
lane during the lift and checks the touchscreen, return position and
motor packets. The missing lane must emit no steps. A separate
out-of-area request must cancel before travel.

The `spare-loss` replay removes the selected spare during a runout
pause. It checks both touchscreen proposals and confirms that only the
original drive and the second spare emit steps. The `spare-bounce`
case restores the first spare's switch and must cancel before travel.

The `change-loss` replay exhausts `T0` during the pending `T1` pause,
checks the panel title, raw extrusion and restored slicer coordinates
after different purge lengths in each direction, then verifies the
step packets for `T1` and the subsequent `T0` spare. The `change-blocked`
case holds the inlet occupied during the same pause. Only the original
cold feed may produce Box steps, and the heater targets must return to zero.

The `material-studio` replay checks the incoming target, adjusted
physical extrusion, panel wait and final unload after a Studio upload.
`material-recovery` changes temperature in both directions across a runout
and a spare. `material-first` starts on the nonzero tool's spare.
`material-abort` cancels during the wait. `material-slip` injects an
encoder edge there. Both must stop before engagement, with no replacement
purge or resume. Temperature observations are synthetic.

The `power-loss-lane` case refuses recovery without a newly armed
lane and checks that continuation emits no feeder steps.
The `power-loss-box` and `power-loss-spare` cases kill Klippy after
a T0 to T1 change, remove the runtime jobs and restart from a private
copy. They check the T1 feed, 215 °C target, incremental extrusion,
return to T0, heater shutdown and motor packets. `power-loss-box-missing`
removes T1 on restart and checks for a retained record and zero steps.
The `power-loss-panel`, `power-loss-panel-lane` and `power-loss-panel-box`
replays use page 56 after process loss. They exercise a press before
permission, refusal of a competing operator command and a fresh touch
after permission. With a connected Box and an external spool,
`power-loss-panel-path` briefly occupies and clears the shared path
between observations. The changed counter revokes permission and leaves
the checkpoint available. `power-loss-discard` clears a pending checkpoint
without starting the continuation.

The `start-spare` replay requests `T1` with both primary lanes empty.
Only the assigned `T1` spare may produce forward or reverse packets.
The `end-normal` and `end-spare` cases verify the final unload after
a normal job and a recovered runout. They check reverse step packets,
raw XYZ, the panel title, cleared path, disarmed guard and heater targets.
The other end cases simulate a blocked inlet, late encoder pulse, abort
during the lift and a final position outside the measured area.

The `dashboard-tune` replay also presses page 17 button 13 during SD
dispatch and checks 50% and 100% speed before ordinary dashboard tuning.
The 2.1.3 `xindi` click handler calls `set_printer_speed` with those two
values. Its print refresh uses `b13` picture pairs 303/305 and 304/73.
Physical button appearance and timing still require panel testing.

The `panel-resume` replay checks that a single-spool job stays paused
before permission and on a touch arriving with the first refresh. A
subsequent touch resumes the same file and the job finishes without
Box drive packets. The `panel-external` replay runs the same job without
a Box dictionary or monitor, checks the page 113 label and verifies that
only the two printer controllers produce packet files. The `recover` replay covers the armed Box path.

The `cancel` and `recover` replays stop the panel bridge before the
job ends, clear the SD file and reopen the same library twice. They check
the original job name, final outcome, duration and filament use against
the native record, including a job from mounted USB media.

The second build uses the bundled ARM64 runtime with both accessories
and intercepts its first serial connection. The third runs the print
service recovery protocol in the power-cycle guest with a synthetic
Klippy socket and busy-job refusal. The guest mounts the disposable disk
at `/var/lib` so both the root handover record and the separate service-owned
`plus4-box` state directory survive reboots. Each boot checks that the
disabled automatic reload preference and a flushed synthetic print
record survive both simulated power cuts and revocation. None of these tests validates physical
motion, heating, the 90-second startup deadline on the printer or a
real power interruption.
