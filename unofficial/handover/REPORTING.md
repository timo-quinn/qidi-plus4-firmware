# MQTT reporting and remote print requests

For the consolidated alpha.18 release, start with [the hlab installation guide](../INSTALL.md).

[reporting.py](reporting.py) implements the report lifecycle described in
the [2.1.3 MQTT comparison](../../docs/firmware/FIRMWARE-2.1.3-MQTT.md).
The handover includes the library and an optional TLS client,
[`mqtt_report.py`](mqtt_report.py). Nothing connects automatically.
The standalone client reads selected Klippy fields and accepts only requests for
status updates. It has no job control, G-code execution, account
enrolment or broker discovery.

## Pair a Link account from the panel

This opt-in bridge feature implements the 2.1.3 QR and account flow
against an operator-provisioned service. It requires an **authorised
signer**, a device identity, an HTTPS origin and a known TLS broker.
The build includes no vendor keys, signer or QIDI binaries. The
[tests](../tests/test_pairing.py) use a disposable HTTPS service and
Mosquitto on loopback. QIDI Link, Studio and the vendor service have
yet to be tested together. Leave this option off without the required
authorisation. Anyone who can see a live code may try to claim the device.

Install `qrcode==7.4.2` and `paho-mqtt==2.1.0` in the Linux bridge
environment. Use a dedicated persistent directory owned by the service
user with mode `0700` outside the checkout, runtime and shared files.
Create the [device report profile](#periodic-https-device-reports) and
a separate pairing file there, each with mode `0600`. The device profile
selects the HTTPS origin, trust roots, region and interface priority for
both enrolment and periodic reports. The first usable interface in that
profile supplies the MAC and IPv4 address, regardless of the tab shown
on the panel. The following pairing example uses a synthetic identity.

```json
{
  "signer": "/run/plus4-signing/request.sock",
  "broker": {
    "host": "broker.example",
    "port": 8883,
    "serial": "example",
    "client_id": "bench-printer",
    "shard": "example",
    "version": "test",
    "ver": "one",
    "mapping": {"standby": ["summary", "idle"]}
  }
}
```

Supply the [broker mapping](#connect-an-authorised-broker) for your
service, optionally including `ca` and `focus_topic`. Leave out the user,
binding, panel alias and credentials. Start the bridge with a **new**
absolute MQTT file path in that directory. For example, add these flags
to the [slicer bridge](SLICER.md#network-view-on-the-213-panel).

```sh
--control --panel-network --network-interface eth0 \
--panel-pairing "$HOME/plus4-private/pair.json" \
--device-report-profile "$HOME/plus4-private/device.json" \
--mqtt-profile "$HOME/plus4-private/mqtt.json"
```

1. From idle Home open Network on the connected 2.1.3 panel. With a
   usable address, tap the account control on page 62. The bridge requests
   a code and opens the status stream before displaying the QR on page 28.
2. Scan only from the intended account. Back cancels the local session.
   [Panel sleep](README.md#panel-sleep-and-wake) also requests cancellation.
   On wake, start again from Network and use the new code.
   The code expires locally after two minutes or four seconds without a
   panel heartbeat. The bridge checks the displayed session, idle printer,
   current network and callback result before accepting credentials.
   If the process is interrupted after the callback, check the account at
   the provider before retrying. A local failure cannot undo a server action.
3. On success, page 105 shows a short nickname or `Linked`. Network
   also displays the first 14 characters of this label. The bridge
   creates the private MQTT file without replacing any existing file,
   starts read-only reporting and reuses that file on restart. The bearer
   token is never saved. [Paired job requests](#paired-job-requests)
   require separate permission. Broker controls, extra queries, model and
   material sharing and agent forwarding stay disabled in this mode.
4. To stop reporting locally, open the account, tap logout and confirm
   on page 107 within 15 seconds. Cancel keeps the session. Confirmation
   stops reporting and saves a [binding-loss marker](#binding-loss).
   If the panel shows `Retry logout`, fix storage and retry before restarting.
   Without a durable marker the old file could reconnect on restart.
   With the marker, the bridge still serves local clients and the account
   button stays hidden. The credentials remain on disk. Revoke them and
   remove the device separately at the provider. Use a fresh profile path
   for an authorised new binding.

### Paired job requests

Use this only for an attended bench test. **Any publisher with access
to the assigned device topic can request heat and motion.** The account
check below restricts which binding can enable jobs. It cannot authenticate
the publisher of each individual message. Enforce the
[broker permissions and job limits](#broker-job-requests) before pairing.

1. In the private pairing file set `job_user` alongside `signer` and
   `broker` to the exact authorised service `userId`, for example
   `"job_user": "bench-operator"`. Use 1–128 ASCII letters, digits,
   underscores or hyphens. Inside `broker` set the assigned `focus_topic`,
   for example `"focus_topic": "d/bench-device"`. A different user ID
   stops enrolment before the callback. The nickname is for display only.
2. Add the following options to the pairing command above. Use a dedicated
   [HTTPS job source](SLICER.md#remote-start) and private library.

   ```sh
   --library "$HOME/plus4-jobs" --job-origin https://jobs.example --mqtt-jobs
   ```

3. Pair as usual. The bridge accepts job requests once it has saved and
   checked the binding and subscribed to the broker. On restart the saved
   user and all fixed broker settings must still match the pairing file.
   The service supplies the MQTT credentials. Keep the private files
   unchanged while running. To use an existing binding its profile must
   already include the assigned device topic.
4. Use the [job methods](#broker-job-requests) and check the status after
   admission. Paired commands can control only jobs submitted through this
   broker. Direct client starts remain under local control. To recover
   control of an active job after a bridge restart, include `--reconnect-job`
   from the original launch. A new QR enrolment never adopts an active job.

Logout or loss of binding stops new broker commands. A pending download
fails at its next check, including a final check while staging the SD file.
After that point a print may already be starting. Logout does **not** cancel
a dispatched print. Verify the printer and use local controls if needed.
An interrupted request still consumes its job ID. Resolve the cause and
check the printer before submitting a new ID.

### Signing and service contract

Use a private Unix stream socket owned and served by the bridge user or
root. For each POST the bridge sends one newline-terminated UTF-8 JSON
object with `origin`, `path` and `body`. The last field is the exact request
body as a string. The signer must authorise the origin, route and device.
It returns one JSON line of at most 8192 bytes with exactly `X-Signature`,
`X-Timestamp`, `X-DeviceId`, `X-Timezone` and `X-Nonce` as strings of 1–1024
printable ASCII characters excluding spaces. The signer receives no
bearer token. The bridge supplies the region and the 2.1.3 compatibility
version `01.02.01.03`. The callback reports the configured build version.
TLS verification is required. Redirects are refused.

| HTTPS POST | Expected exchange |
| --- | --- |
| `/auth/v1/device/get/bindCode` | Send `serialNumber` and read the code from `data`. |
| `/auth/v1/get/bind/status` | Send `serialNumber` and read `text/event-stream`. Handle `qr_invalid`, `qr_used`, `user_info` and `bind_success`. |
| `/auth/v1/device/bind/callback` | Use the token from `user_info` once as a bearer credential. Send serial, MAC, IPv4, firmware version, region, `bind` and `directMqtt`. |

The stream must supply a string `userId` and a token before success.
The final `mqttIp` must match the configured host or host and port.
The bridge checks any echoed serial and user ID and validates
`mqttAccount` and `mqttPassword` before saving. No P2P licence or video
session is provisioned.

The 2.1.3 xindi export in `decompiled.c` covers the common headers
(7333–7447), Network and QR drawing (49956–50247, 50621–50683, 50818–50943,
51757–51816), page transitions (159431–159489, 160721–160851),
stream handlers (130311–130890), binding requests (144738–145646)
and QR fragment including the spelling `regin` (145882–145938).
The socket contract, session limits and local logout are independent
implementation choices.

## Connect an authorised broker

Use a separate account on a broker you administer or have explicit access
to. Provision publish access only for the assigned `up/<shard>` and
`u/<user>` topics. For optional focus requests, limit subscribe access to
one assigned `d/<device>` topic. Only trusted clients should be able to
publish there. Anyone with publish access can request the public process
values, including temperatures and positions. Configure a packet size
limit on the broker. The reporter discards focus payloads over 16 KiB
after delivery.

Use a dedicated virtual environment with Python 3.8 or newer and
[Eclipse Paho](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html)
2.1.0. Run as the print service user. Keep the JSON profile outside the
checkout and runtime directory in a private regular file owned by that
user with mode `0600`. The following example uses synthetic routes and
work states. Obtain the complete mapping for your service before use.

```json
{
  "host": "localhost",
  "port": 8883,
  "ca": "/absolute/path/to/bench-ca.pem",
  "client_id": "bench-printer",
  "username": "bench-reporter",
  "password": "replace-locally",
  "serial": "example",
  "version": "test",
  "ver": "one",
  "shard": "example",
  "user": "viewer",
  "bound": true,
  "focus_topic": "d/bench-printer",
  "mapping": {
    "standby": ["summary", "idle"],
    "printing": ["jobState", "busy"],
    "paused": ["jobState", "paused"],
    "complete": ["jobState", "finished"],
    "cancelled": ["jobState", "cancelled"],
    "error": ["klipper", "error"],
    "shutdown": ["klipper", "shutdown"]
  }
}
```

Omit `ca` for system trust. The host must match the certificate. For
summary-only operation omit `focus_topic` and use an empty `user` when
unbound. Binding is supplied by the operator. The reporter never reads
vendor identities or passwords. Never commit a populated profile.

```sh
python3 -m venv "$HOME/plus4-reporter"
"$HOME/plus4-reporter/bin/python" -m pip install paho-mqtt==2.1.0
"$HOME/plus4-reporter/bin/python" -IB /usr/local/lib/plus4-handover/mqtt_report.py "$HOME/plus4-report.json"
```

A focus request uses `focus.start`, `focus.renew` or `focus.full`.
For example, supply a future `expireAt` in epoch milliseconds and a field
selection under `objects.objects`. Replace the example expiry before use.

```json
{
  "event": "request",
  "serialNumber": "example",
  "data": {
    "action": "focus.start",
    "expireAt": 1893456000000,
    "objects": {"objects": {"extruder": ["temperature"], "print_stats": null}}
  }
}
```

The request can also use top-level fields and the original direct
`objects` map. Each field can appear only once across the envelope and
`data`. If present, `serialNumber` must match the configured printer and
`event` must be `request`. A focus message cannot include a method call.
Both `null` and `[]` select every permitted field of one object. Private
fields remain excluded even when all fields are selected.

The client drops retained messages delivered on subscription. It samples
roughly every half second and reopens a clean connection on transient
transport loss with a two to sixty second backoff. Each retry reloads
the profile. Stop and restart the process to change an active binding.
Authentication or certificate failures, a changed Klippy instance in
the session and missing work states stop the process. Ctrl+C requests
offline presence and a clean disconnect. Like 2.1.3 it sets no last will,
so abrupt loss can leave stale presence at the broker.

## Periodic HTTPS device reports

The bridge can use the [2.1.3 periodic reporting schedule and six device
fields](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md#device-reporting)
with an authorised HTTPS receiver. This is independent of the local
dashboard network view. No origin is built in. Omit
`--device-report-profile` to leave these reports off.

Use a separate private JSON file with the same ownership and permissions
as the MQTT file. The following example selects Wi-Fi before Ethernet.
Use only a receiver authorised to receive the printer identity, MAC and
IPv4 address and to revoke this local MQTT binding.

```json
{
  "origin": "https://reports.example",
  "region": "test",
  "interfaces": ["wlan0", "eth0"],
  "ca": "/absolute/path/to/bench-ca.pem"
}
```

Omit `ca` for the system trust store. Give one or two distinct interface
names in priority order. Install `iproute2`. The bridge reads its own
interfaces and sends the first available non-link-local IPv4 address and
its interface MAC, even for an **unbound** profile. Use the printer host
when the receiver expects printer addresses. The operator provides the
serial, binding state and firmware version in the MQTT profile. Keep
the version accurate for this independent build.

```sh
"$HOME/plus4-reporter/bin/python" -IB /usr/local/lib/plus4-handover/slicer.py \
  --mqtt-profile "$HOME/plus4-report.json" \
  --device-report-profile "$HOME/plus4-device.json"
```

The reporter checks once per hour using a monotonic clock. A bound
profile becomes eligible after one hour and an unbound profile after
twelve. Changing the profile requires a restart, which resets the timer.
No address skips the attempt. The next interval begins when a request
finishes, including transport failures. There is no startup request.

The bridge posts JSON to `/community/v1/device/status/report` with
`serialNumber`, `bind`, `macAddress`, `ipAddress`, `firmwareVersion`
and `region`. It sends no broker password, API key or vendor headers.
Redirects are ignored. This does not enrol a printer or establish that
the vendor accepts these requests.

### Binding loss

An HTTPS 4xx or 5xx response with a top-level integer `code` of `40004`
stops a bound bridge's MQTT session and periodic reports. This does not
cancel a print, stop local monitoring or delete an account. Check any
command already admitted. Invalid JSON, oversized responses, a bare
HTTP error or the same code in a successful response do not revoke access.

The bridge creates a private `.unbound` marker beside the broker file,
for example `plus4-report.json.unbound`. Keep this directory private
and writable. Both the bridge and standalone reporter refuse to load that
profile while the marker exists. The credentials themselves remain
unchanged. If marker storage fails, the current session stops but the
block may not survive a restart. Disable the old profile before restarting.
After authorised re-enrolment, provision a fresh private broker profile
at a new path. Do not reuse credentials for a lost binding.

## Read-only broker queries

Add `--mqtt-queries` to a bridge with a private `--mqtt-profile`, a bound
user and an assigned device topic. This option shares selected process
data on `up/<shard>`. Limit read access to that topic. Print controls,
model files and manual material labels each require separate permissions.
Use the same serial number, freshness rules, JSON-RPC ID and
[outer request fields](#broker-job-requests) as a job request.

| Method | Example params | Result |
| --- | --- | --- |
| `server.info` | `{}` | Klippy connection and state, bridge version and the MQTT component subset. |
| `printer.info` | `{}` | State, empty state message and independent printer identity. |
| `printer.objects.list` | `{}` | Sorted `objects` names with at least one public field in the current sample. |
| `server.mqtt.mqtt_status` | `{}` | `{"mqtt_status":"online"}` while servicing queries. |
| `printer.objects.query` | `{"objects":{"print_stats":["state"],"extruder":["temperature"]}}` | One Klippy sample with `eventtime` and `status` under the same public field limits as focus. |
| `printer.objects.subscribe` | `{"objects":{"print_stats":null}}` | Register the request ID for this connection. The result is `{"status":"ok"}`. |
| `printer.objects.subscribe` | `{"objects":{}}` | Remove the same request ID. |

These discovery calls take no arguments. They use the same active user,
device topic and Klippy instance as the object query. The list includes
derived objects, such as `display_status` when the virtual SD card supplies
progress. It omits empty selections and private service objects. Clients
should refresh it as printer state changes. No system hostname, error
text, storage locations or local configuration are returned.

The stock 2.1.3 MQTT request handler invokes dispatch (`coroutines.c`
lines 46179–46185). The independent bridge implements only the methods
listed here and the separately authorised operations below. The TLS
loopback test sends all four discovery requests through Mosquitto before
starting live focus updates. It does not establish vendor app compatibility.

The 2.1.3 MQTT special request handler checks the object map, adds or
discards the ID and returns the acknowledgement (`coroutines.c` lines
34412–35127). Use `focus.start` separately for a live feed. Registration
does not replace the current selection or start a second feed. The
bridge holds up to 32 IDs per connection and clears them on disconnect.
An invalid selection cannot change an existing registration.

The query path checks a fresh sample against the commissioned service
instance. A missing object contributes no fields. A request for private
fields fails before sampling. Tests use synthetic identities, a loopback
TLS broker and a Klippy fixture.

## Model configuration replies

The 2.1.3 `MQTTClient._handle_model_config_request` handler reads UTF-8
`*.json` files from `QIDI_Client/resource/model_config` and keys the
response by filename stem. The firmware update archive inspected here
contains no such model files. The [local endpoint](SLICER.md#model-configuration)
uses operator-selected files and rejects invalid input before serving
clients. It never scans a vendor installation.

To share the same snapshot over a provisioned TLS broker, add
`--mqtt-models` alongside `--model-config` and `--mqtt-profile`. Use
a bound user and a dedicated device topic. Send `server.mqtt.model_config`
with no parameters in the [request envelope below](#broker-job-requests).
Anyone with access to the uplink can read the full model data in the
QoS 1 reply. Job access and model sharing are independent permissions.
A local Mosquitto test checked the correlated reply with synthetic data.
The vendor service and app have not been tested.

## Local broker controls

The bridge supports the local stock MQTT methods below. Keep the
standalone reporter stopped. Use a dedicated broker account, set
`--control --mqtt-profile /private/main.json --mqtt-control` and
configure the broker ACLs for each extra application topic. Every
authenticated control client can use the enabled operations. Incoming
device messages cannot invoke them.

| JSON-RPC method | HTTP POST under `/server/mqtt/` | Input and result |
| --- | --- | --- |
| `server.mqtt.mqtt_status` | `mqtt_status` | No parameters. Also accepts GET and works without control. Returns `{"mqtt_status":"online"}` or `{"mqtt_status":"offline"}`. |
| `server.mqtt.connect` | `connect` | No parameters. Resume reporting and wait for the online status. |
| `server.mqtt.disconnect` | `disconnect` | No parameters. Close this session, stop retries and return offline status. |
| `server.mqtt.server_change` | `server_change` | Select a provisioned name with `{"server":"lab"}`. Returns the selected server on connection or a region error for an unknown name. |
| `server.mqtt.publish` | `publish` | Send `{"topic":"bench/status","payload":{"ready":true},"qos":1,"retain":true}`. Returns the topic on completion. |
| `server.mqtt.subscribe` | `subscribe` | Read one message with `{"topic":"bench/status","timeout":2}`. Returns the topic and decoded payload, including a retained message if present. |

Add `--mqtt-publish bench/status` and `--mqtt-subscribe bench/status`
independently. Repeat each flag for additional exact topics. Device,
user and reporting routes, wildcards and system topics are reserved.
The default QoS is 0. Levels 1 and 2 are supported. Retention defaults to
false. Omitted or null payload sends zero bytes, which can clear a retained
value when sent with retention. Strings use UTF-8. Other JSON values use
JSON encoding. Reads try JSON first and fall back to plain UTF-8.
Keep payloads within 16 KiB. Use up to eight pending requests with
one reader per topic. Timeouts are positive seconds up to 30, default 5.
A timed-out publish may already have reached the broker. Check before
retrying. Pending requests end on disconnect.

For a second region, add `--mqtt-server lab=/private/lab.json` with
the same serial, version fields, bound user and device topic. The
primary profile is named `default`. The bridge rechecks the primary
and selected profiles on each connection. Restart after editing them.
Binding loss stops the worker even if a client requests reconnection.
By default the region choice and manual disconnect last until the bridge restarts.
Region switching is unavailable with `--mqtt-jobs` or
`--device-report-profile` because those features rely on a fixed origin.
Only provision regions trusted with the same data and topic permissions.

The 2.1.3 MQTT export registers the POST routes in `decompiled.c`
lines 76174–77012. The handlers in `coroutines.c` cover disconnect
(1521–1780), region selection (22716–23400), connect (27655–28150),
publish (38495–39398) and a single-message read (52801–54500).
The permission flags, limits and region provisioning are independent
bridge choices. The [TLS tests](../tests/test_cloud.py) use synthetic
profiles on a loopback broker. Vendor regions and app behaviour remain
unverified.

### MQTT regions on the 2.1.3 panel

To let anyone at the idle panel switch reporting on or off and choose a
broker, add these options to the [bridge](SLICER.md) on the printer.
Use a dedicated private library directory and keep the [broker
profiles](#connect-an-authorised-broker) outside it.

```sh
--library /private/jobs --control --panel-network --network-interface eth0 \
  --mqtt-control --mqtt-profile /private/main.json \
  --mqtt-server lab=/private/lab.json --panel-mqtt
```

The switch on Network (62) controls this bridge's MQTT connection.
It shows whether reporting is enabled. Check `server.mqtt.mqtt_status`
for actual connectivity. **Off does not isolate the printer from the
internet.** Local clients retain access and separately configured services
such as notification delivery keep their own permissions. The stock switch
also changes host packet filtering (`set_mks_connection_method` and
`set_isnet`, lines 49916–49948 and 26174–26361). This implementation
leaves the host firewall untouched.
While enabled, open Server (63) to see up to five profiles per page.
Refresh returns to the first page. Choose a row to request a switch.
Wait for the result and tap back to see the current selection.

Use up to 32 names including `default`, each with 1–24 ASCII letters,
digits, underscores or hyphens. Pick short public labels. Only labels and
switch state appear on the screen. No broker discovery or arbitrary
address entry is available. Pairing, device reports and broker job requests
require separate configurations.

With `--panel-mqtt`, both local client and panel changes persist in
`jobs.sqlite3`. The bridge starts enabled on `default` on first use.
Keep the flag, library and profile names stable across restarts. Removing
the flag or using a fresh library starts reporting on the primary profile.
If a saved name disappears, restore its profile before restarting.
Once switching begins the bridge saves the previous region as disabled,
then commits the new selection when connected. A failed connection leaves
reporting off. Recheck the profiles and switch it back on to retry.

The 2.1.3 xindi export describes Network and Server controls in
`decompiled.c` lines 50169–50252, 53170–53410 and 159420–159617.
Lines 55954–55989 and 160857–160871 cover progress and result navigation.
The bridge uses page 108 while waiting, 109 for confirmed success and
110 for failure or no confirmation within 15 seconds. The failure artwork
is inferred. [Offline replays](../tests/test_pairing.py) use a local TLS
broker and simulated panel. Physical rendering and QIDI service
interoperability remain unverified.

## Broker job requests

Run the [slicer bridge](SLICER.md#remote-start) with `--mqtt-profile`
to share the reporter with the bridge. This pins the profile at startup and
keeps the same commissioned Klipper instance across reconnects. Restart
the bridge to change the binding. Stop the standalone client first.
`GET /server/mqtt/mqtt_status` and `server.mqtt.mqtt_status` return
`mqtt_status` set to `online` or `offline` for this connection.

The separate `--mqtt-jobs` option gives publishers on the assigned
`d/<device>` topic authority to start, pause, resume and cancel remote
jobs, **including heating and motion**. Only use it on a supervised
bench with restricted publishers, a trusted broker, accurate clocks and a
dedicated [job origin](SLICER.md#remote-start). The broker and subscribers
on the device topic can see the download URL. Do not retain commands.
The bridge ignores messages marked retained on delivery. Broker access
controls must also prevent unauthorised live publishes.

```sh
"$HOME/plus4-reporter/bin/python" -IB /usr/local/lib/plus4-handover/slicer.py \
  --control --library "$HOME/plus4-jobs" --job-origin https://jobs.example \
  --mqtt-profile "$HOME/plus4-report.json" --mqtt-jobs
```

For the independent profile send an `event` of `request`, the assigned
`serialNumber` and a `ts` in epoch milliseconds, at most ten seconds old
or one second ahead. Put the JSON-RPC object in `data` and use a distinct
`id` per operation. The bridge sends a QoS 1 `ack` to `up/<shard>` with
the method in `action` and the correlated result or error in `data`.

| Method | Parameters and limits |
| --- | --- |
| `printer.print.start` | Same as the HTTPS start example. A local filename alone is refused. The reply acknowledges admission only. |
| `server.cloud.job` | No parameters. The latest transfer status omits the filename. |
| `server.mqtt.mqtt_status` | No parameters. Reports the broker connection state. |
| `printer.print.pause`, `printer.print.resume`, `printer.print.cancel` | Only `uid` for the current remote request in this bridge session. Request IDs are consumed per UID in the library, even on refusal after admission. |

A pending cancellation stops the download. After dispatch, Klipper checks
the service, sample time, selected SD file and job identity. Resume only
applies to an ordinary pause. It cannot confirm a filament change or
clear a Box fault. During an active colour exchange, cancellation signals
the exchange to stop at a check between operations. Confirm the actual
printer state after every command. Arbitrary scripts and file management
are unavailable on the broker.

By default, an active job needs local controls after a bridge restart.
With [`--reconnect-job`](SLICER.md#reconnect-to-an-active-remote-job) and
`--mqtt-jobs` on both launches, a matching active job accepts new scoped
commands again. Keep the same broker host, port, client ID, username,
device serial, shard, bound user, topic and trusted CA certificates.
Switching broker command access on for the first time cannot grant it
control over a previously started print. The original request IDs remain
consumed. A recovered `server.cloud.job` response still omits the filename.

## Session interface

1. Construct `Session` with a connected client, an authorised identity
   and explicit `version` and `ver` strings. The client's `publish` takes
   a topic, JSON text, `qos` and `retain`. For QoS 1 it must return a
   handle whose `is_published()` indicates broker acknowledgement.
   Call all session methods on one event loop.
2. Call `connect(shard=..., user=...)` with the current routing record
   each time the transport connects or the binding changes. Missing
   identifiers clear those routes, and subscriptions and pending
   acknowledgements cannot carry over. Call `close()` before a clean
   disconnect or `reset()` on transport loss.
3. Pass only authorised `focus.start`, `focus.renew` and `focus.full`
   requests to `focus`. The selected object map uses arrays of field
   names. An empty array selects all fields permitted by `PUBLIC`.
   Unrecognised objects and fields are refused. Job filenames, local
   paths, service tickets and arbitrary Klipper objects are excluded.
4. Call `observe` regularly with monotonic seconds, a fresh Klippy
   `objects/query` result including `plus4_handover`, a mapping from
   states to `(event, workState)` and the current `bound` flag. Supply
   an independently verified state map. Unknown states and a changed
   print service invalidate the session. For asynchronous focus queries
   use `report` with the original token returned by `focus` to discard
   superseded results. `poll` services summary timers between samples.

The `up/<shard>` route carries retained presence and debounced summaries.
The publisher waits one quiet second, then requires a QoS 1 acknowledgement
within five seconds before remembering a summary. Failure triggers another
attempt after five seconds within the five-minute retry window. A newer
transition supersedes a retry. The job summary uses the supplied
`print_stats.uid` when present and [the stock `native` fallback](../../docs/firmware/FIRMWARE-2.1.3-MQTT.md#where-to-fix-it)
when absent or empty. The fallback identifies a local job and is shared
by successive prints. For a [remote start](SLICER.md#remote-start)
the independent Klipper service associates the remote UID with a unique
staged filename. The reporter reads that UID without querying the path.
Selecting a different local file restores the local fallback. The
reporter itself has no authority to start or download a job.

The `u/<userId>` route receives focused `printer_subscribe_status`
updates. A client may select printing speed and extrusion factors, fan
speeds, printer and Box temperatures and display progress. The
`fan_generic cooling_fan` speed mirrors `fan`. The bridge also reports
[QIDIStudio's case light](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L989-L995)
as `output_pin caselight.value`. Only the current and total layer counts
are public within `print_stats.info`.

The bridge can include [the plate number](https://github.com/QIDITECH/QIDIStudio/blob/75478ed9937960818a81debeffef76e30096a7db/src/slic3r/GUI/QDSDeviceManager.cpp#L938-L945)
as a string in `print_stats.plateindex` during printing and pauses.
For a [local plate](SLICER.md#saved-3mf-plates), the integrated bridge
uses the SD filename to find the staged record for this Klippy instance.
It removes that filename before reporting. Plain G-code reports `"1"`.
A remote job needs an active Klippy UID matching a started transfer.
A remote history record cannot substitute for that match. Unknown jobs
and the standalone reporter omit the field.

Query tests used a local TLS broker with a paused local job and a
reconnected remote job. The field checks use the public device view
source. The desktop application's WebSocket handshake remains unverified.

The `print_stats_manager` selection exposes `main_status` and the [macro step counter](SLICER.md#live-print-phases)
`current_step`. Free-form macro
messages and saved status stacks stay local. The reporter
uses virtual SD progress when the display object is absent. Neither the
job UID nor the display message is available through focus.
The first nonempty sample bypasses rate limiting. Later samples
send changed fields, periodic full snapshots and explicit full requests.
Renewal can adjust expiry, interval and full sync period together without
resetting the selected objects or the last reported values.

## Box subscriptions

A bound client can select the [stock Box objects](SLICER.md#box-status-and-material-labels)
with a `focus.start` request. For example, use this `objects` map with
a future `expireAt` in milliseconds.

```json
{
  "multi_color_controller": ["box_count", "operation", "auto_reload_detect"],
  "box_extras": ["loaded_slot", "e_endstop_state"],
  "box_stepper slot0": ["runout_button"],
  "aht10 box1": ["temperature", "humidity"]
}
```

Select `multi_color_controller.box` for the base 441-field dictionary.
The lane's `read_rfid_state` is 1 during an observed stationary read.
This flag does not enable label sharing. With
[`--studio-box-status`](SLICER.md#qidistudio-box-activity) on the slicer
bridge, queries and focus updates include eight more fields for Box
activity and faults. The bridge uses the guard reason locally to check
for a planned path release. Subscribers cannot select the reason.
The standalone reporter keeps the base dictionary.

Allow room for the full response on the broker. The 16 KiB input limit
applies only to inbound requests. The reporter builds the client objects
from native sensor readings and a summary of the current operation. It
reports the [reload setting](SLICER.md#automatic-reload) and both
[reader settings](SLICER.md#automatic-stationary-reads). Subscribers
cannot change them. By default `last_load_slot` reflects verified loads observed during
reporting and assigned labels stay local. Fault descriptions,
service tickets and commissioned material definitions always stay local.
A missing or invalid lane sample cannot establish a load.

If Klipper leaves the ready state or the Box goes offline, direct Box
temperature and humidity fields become null. A failed air measurement
clears both air readings, including the temperature alias. The two probe
readings are independent. If a previously reported sensor disappears,
focus sends nulls once and includes them in full updates until recovery.
The next good reading is reported even when it matches the last good
value. One-off discovery omits absent objects. Clients should discard
cached readings on null. See the [QIDIStudio limitation](SLICER.md#box-status-and-material-labels).

#### Share assigned material labels

To share [manually assigned labels](SLICER.md#import-and-label-a-spool)
and any [stationary reader labels](SLICER.md#read-a-stationary-spool),
run the bridge with `--mqtt-materials`, `--control`, `--filament-presets`
and `--mqtt-profile`. The profile must have a bound user and a device
focus topic. Restrict both topics to trusted clients. This option
shares the local Box view with the reporting session. It works without
`--mqtt-jobs` and grants no MQTT commands. The standalone reporter does
not share labels.

Select `multi_color_controller.box` or `box_extras.boxes` for Box lanes
and `multi_color_controller.extra` for an external spool. Subscribers can
see material names, types, identifiers, vendors, colours and temperature
ranges. The Box views also indicate which labels came from the reader.
Selecting `box_extras.auto_refill` or the full controller Box view
includes [refill groups](SLICER.md#refill-groups) with matching names,
colours and lane labels. Without material sharing these lists stay empty.
The reporter cannot request a scan and receives no raw tag data.
A lane change or loss of the external inlet signal clears the
affected label. A superseded sample waits for a fresh reading. A full
sync request stays pending during that wait. The bridge never uses
reported labels to select temperatures or change the print profile.

## Agent broadcasts

On the [local bridge](SLICER.md#agent-events-and-service-status), use
`--control --mqtt-profile /path/to/profile.json --mqtt-agent-event fixture:ready`
to forward only `ready` broadcasts from the agent named `fixture`.
Repeat the option for additional exact pairs. The private profile must
specify a bound user. No device subscription or `--mqtt-jobs` is needed.

**Every authenticated control client can claim an available agent name.**
Enable this only with trusted clients and subscribers. The entire event
data is shared with the configured user. Keep it free of credentials,
private files and personal data. Connection metadata, ordinary agent
events and lifecycle notifications stay local.

The reporter wraps `notify_agent_event` in `notify_from_printer` on
`u/<user>`. Delivery is best effort, non-retained QoS 0. It drops events
when offline or when eight are waiting, expires them after five seconds
and clears pending messages on disconnect. Local acceptance does not
confirm delivery. The 2.1.3 MQTT export assigns the event topic from
the user route in `decompiled.c` lines 4640–4662. The agent callback
builds the notification and envelope in `coroutines.c` lines 35635–36080.
A loopback WebSocket and TLS Mosquitto test checks the user message.

## Evidence and limits

The 2.1.3 static export sets `klipper_status_topic` from `user_notify_topic`
in `decompiled.c` lines 4682–4696 and uses it at line 55859. The summary
uses `moonraker_status_topic` at `coroutines.c` line 29404. The wrapper
fields come from `decompiled.c` lines 51918–52146. The libraries use an
epoch millisecond timestamp and interpret `expireAt` as epoch milliseconds,
`intervalMs` as milliseconds and `fullSyncIntervalSec` as seconds.
Confirm expiry units, version values, identity, state mappings and
presence payloads against an authorised service before deployment.

The [2.1.3 routine index](../../analysis/firmware/2.1.3/mqtt-routines.csv)
covers the MQTT dispatcher. The static export assigns the device request
topic and shard response route in `decompiled.c` lines 69132–69201 and
4346–4418. `coroutines.c` lines 46181–47133 show dispatch, the `ack`
wrapper and nested request fields. Lines 46778–46909 handle a dictionary
in `data` when the outer message has no method. Lines 48830–48960 cover
renewal timing. Lines 50022–50108 make two successive `objects` lookups
and store the second result as `focus_objects`. The request event, timestamp checks, mandatory UID for controls,
action value and error conventions here are independent assumptions.
[Bridge tests](../tests/test_cloud.py) use a loopback TLS broker, HTTPS
source and a simulated printer endpoint. They check acknowledgement IDs,
duplicate refusal, print controls and transfer cancellation races.

[Session tests](../tests/test_reporting.py) use an in-memory client.
The [print replay](rehearsal.py) samples a paused virtual SD job in packaged
Klippy through the reporter's field selection and checks that it can
report a chamber reading, the selected remote UID and the subsequent local
fallback. [Transport tests](../tests/test_mqtt.py) use TLS,
a disposable password file and a second client on a loopback Mosquitto
broker. Install Mosquitto, `mosquitto_passwd`, OpenSSL and the repository
test dependencies on Linux to run them. These checks exercise the
independent profile. They do not verify QIDI's broker, request envelope,
[account binding or P2P](../../docs/firmware/FIRMWARE-2.1.3-XINDI.md),
phone notifications or cloud service acceptance.
